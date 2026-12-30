// Package main is the entry point for the TF2 server agent.
// The agent manages TF2 containers on cloud instances and persistent hosts.
package main

import (
	"context"
	"encoding/json"
	"fmt"
	"log"
	"os"
	"os/signal"
	"runtime"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/summon/agent/boot"
	"github.com/summon/agent/host"
	"github.com/summon/agent/podman"
	"github.com/summon/agent/sysinfo"
	"github.com/summon/agent/websocket"
)

// Config holds agent configuration from environment
type Config struct {
	Mode           string
	BackendURL     string
	AuthToken      string
	InstanceID     string
	ReservationID  string
	HostID         int
	CredentialFile string
	HostStateDir   string
	HeartbeatSec   int
}

// agentVersion is injected by release builds with -X main.agentVersion=...
var agentVersion = "0.2.13"

// agentFeatures tells the backend which optional behaviours this cloud agent
// supports. boot-handover: a container.reconfigure received while the image is
// still pulling switches the boot to the new reservation. rcon-gateway: the
// agent runs the reservation owner's restricted RCON endpoint.
const agentFeatures = "boot-handover,rcon-gateway"

// Global state
var (
	bootSeq         *boot.Sequence
	podmanClient    *podman.Client
	initialConfigCh = make(chan boot.ReservationConfig, 1)
	// Closed when the latest reconfigure has finished replacing the previous
	// boot, so reconfigures never run two containers at once.
	reconfigureDone chan struct{}
)

func loadConfig() *Config {
	cfg := &Config{
		Mode:           strings.ToLower(strings.TrimSpace(os.Getenv("AGENT_MODE"))),
		BackendURL:     os.Getenv("BACKEND_URL"),
		AuthToken:      os.Getenv("AUTH_TOKEN"),
		InstanceID:     os.Getenv("INSTANCE_ID"),
		ReservationID:  os.Getenv("RESERVATION_ID"),
		CredentialFile: os.Getenv("CREDENTIAL_FILE"),
		HostStateDir:   os.Getenv("HOST_STATE_DIR"),
		HeartbeatSec:   10,
	}
	if cfg.Mode == "" {
		cfg.Mode = "cloud"
	}
	if cfg.HostStateDir == "" {
		cfg.HostStateDir = "/var/lib/summon-agent"
	}
	if value := os.Getenv("HOST_ID"); value != "" {
		cfg.HostID, _ = strconv.Atoi(value)
	}

	if v := os.Getenv("HEARTBEAT_INTERVAL_SEC"); v != "" {
		if n, err := strconv.Atoi(v); err == nil && n >= 1 && n <= 60 {
			cfg.HeartbeatSec = n
		} else {
			log.Printf("Invalid HEARTBEAT_INTERVAL_SEC=%q (expected 1-60); using %ds", v, cfg.HeartbeatSec)
		}
	}

	if cfg.BackendURL == "" {
		log.Fatal("BACKEND_URL environment variable required")
	}
	if cfg.Mode != "cloud" && cfg.Mode != "host" {
		log.Fatalf("AGENT_MODE must be cloud or host, got %q", cfg.Mode)
	}
	if cfg.Mode == "host" {
		if cfg.HostID <= 0 {
			log.Fatal("HOST_ID environment variable required in host mode")
		}
		if cfg.CredentialFile == "" {
			log.Fatal("CREDENTIAL_FILE environment variable required in host mode")
		}
		credential, err := os.ReadFile(cfg.CredentialFile)
		if err != nil {
			log.Fatalf("Unable to read host credential: %v", err)
		}
		cfg.AuthToken = strings.TrimSpace(string(credential))
		if cfg.AuthToken == "" {
			log.Fatal("Host credential file is empty")
		}
	} else {
		if cfg.AuthToken == "" {
			log.Fatal("AUTH_TOKEN environment variable required")
		}
		if cfg.InstanceID == "" {
			log.Fatal("INSTANCE_ID environment variable required")
		}
	}

	// Check config file for potentially updated credentials from warm pool reconfigure
	// The config file may have newer auth_token and instance_id if the agent was
	// reconfigured for a different reservation
	for _, configPath := range boot.ConfigFilePaths() {
		if cfg.Mode != "cloud" {
			break
		}
		data, err := os.ReadFile(configPath)
		if err != nil {
			continue
		}

		var fileConfig struct {
			AuthToken  string `json:"auth_token"`
			InstanceID string `json:"instance_id"`
		}
		if err := json.Unmarshal(data, &fileConfig); err != nil {
			log.Printf("Warning: Failed to parse config file %s: %v", configPath, err)
			continue
		}
		if fileConfig.AuthToken == "" || fileConfig.InstanceID == "" {
			continue
		}

		// Config file has credentials - use them instead of env vars.
		// This happens after a warm pool reconfigure.
		log.Printf("Found updated credentials in config file %s, using instance_id: %s", configPath, fileConfig.InstanceID)
		backendURL, err := websocket.WithInstanceID(cfg.BackendURL, fileConfig.InstanceID)
		if err != nil {
			log.Printf("Warning: Failed to point backend URL at %s: %v", fileConfig.InstanceID, err)
			continue
		}
		cfg.BackendURL = backendURL
		cfg.AuthToken = fileConfig.AuthToken
		cfg.InstanceID = fileConfig.InstanceID
		break
	}

	return cfg
}

func main() {
	log.SetFlags(log.LstdFlags | log.Lshortfile)
	if len(os.Args) == 2 && os.Args[1] == "--self-check" {
		if runtime.GOOS != "linux" || runtime.GOARCH != "amd64" {
			log.Fatalf("unsupported platform %s/%s", runtime.GOOS, runtime.GOARCH)
		}
		fmt.Printf("summon-agent %s protocol %d OK\n", agentVersion, host.ProtocolVersion)
		return
	}
	log.Printf("TF2 Agent %s starting...", agentVersion)

	cfg := loadConfig()
	if cfg.Mode == "host" {
		runHost(cfg)
		return
	}
	runCloud(cfg)
}

func runCloud(cfg *Config) {
	log.Printf("Instance ID: %s", cfg.InstanceID)
	log.Printf("Backend URL: %s", cfg.BackendURL)

	// Initialize Podman client
	podmanClient = podman.NewClient("")

	// Create WebSocket client
	wsClient := websocket.NewClient(cfg.BackendURL, cfg.AuthToken)
	wsClient.SetHeader("X-Summon-Agent-Features", agentFeatures)

	// Connect to backend
	if err := wsClient.Connect(); err != nil {
		log.Fatalf("Failed to connect to backend: %v", err)
	}
	defer wsClient.Close()

	// Start message handler
	go handleMessages(wsClient)

	// Start heartbeat (before boot so stats are available during provisioning)
	go runHeartbeat(wsClient, time.Duration(cfg.HeartbeatSec)*time.Second)

	// Wait for initial config from backend (sent via WebSocket after connect).
	// Fall back to local config file if it exists (backwards compatibility /
	// agent restart after warm pool reconfigure).
	var reservationConfig *boot.ReservationConfig
	select {
	case cfg := <-initialConfigCh:
		log.Println("Received initial config from backend via WebSocket")
		reservationConfig = &cfg
	case <-time.After(30 * time.Second):
		log.Println("Timeout waiting for initial config from backend, checking local config file")
	}

	// Run boot sequence with the received config (or fall back to local file)
	var seq *boot.Sequence
	if reservationConfig != nil {
		seq = boot.NewSequenceWithConfig(wsClient, reservationConfig)
		// Save config locally so agent can reconnect after restart
		if err := seq.SaveConfig(); err != nil {
			log.Printf("Warning: Failed to save config: %v", err)
		}
	} else {
		seq = boot.NewSequence(wsClient)
	}
	bootSeq = seq
	if err := seq.Run(); err != nil {
		log.Printf("Boot sequence failed: %v", err)
		if !seq.Superseded() {
			wsClient.SendBootProgress("boot_failed", 0, err.Error())
		}
		// Keep running to allow debugging
	}

	// Wait for shutdown signal
	sigChan := make(chan os.Signal, 1)
	signal.Notify(sigChan, syscall.SIGINT, syscall.SIGTERM)
	<-sigChan

	log.Println("Shutting down agent...")
}

func runHost(cfg *Config) {
	log.Printf("Instant host ID: %d", cfg.HostID)
	log.Printf("Backend URL: %s", cfg.BackendURL)

	wsClient := websocket.NewClient(cfg.BackendURL, cfg.AuthToken)
	for {
		if err := wsClient.Connect(); err == nil {
			break
		} else {
			log.Printf("Host connection failed: %v", err)
		}
		if deadline, pending := host.PendingUpdateDeadline(cfg.HostStateDir); pending && time.Now().After(deadline) {
			log.Printf("Updated agent did not complete its backend handshake; rolling back")
			if err := host.RollbackPendingUpdate(cfg.HostStateDir); err != nil {
				log.Fatalf("Agent update rollback failed: %v", err)
			}
			executable, err := os.Executable()
			if err != nil {
				log.Fatalf("Resolve rolled-back executable: %v", err)
			}
			if err := syscall.Exec(executable, []string{executable}, os.Environ()); err != nil {
				log.Fatalf("Start rolled-back agent: %v", err)
			}
		}
		time.Sleep(5 * time.Second)
	}
	defer wsClient.Close()

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	controller := host.NewController(host.Config{
		HostID: cfg.HostID, StateDir: cfg.HostStateDir, Credential: cfg.AuthToken,
		AgentVersion: agentVersion, Heartbeat: time.Duration(cfg.HeartbeatSec) * time.Second,
	}, wsClient, podman.NewClient(""))
	if err := controller.Run(ctx); err != nil {
		log.Fatalf("Host controller failed: %v", err)
	}
	log.Println("Persistent host agent stopped")
}

func handleMessages(client *websocket.Client) {
	for msg := range client.Messages() {
		var baseMsg struct {
			Type string `json:"type"`
		}
		if err := json.Unmarshal(msg, &baseMsg); err != nil {
			log.Printf("Failed to parse message: %v", err)
			continue
		}

		switch baseMsg.Type {
		case "container.initial_config":
			log.Println("Received initial config from backend")
			handleInitialConfig(msg)
		case "container.stop":
			log.Println("Received container.stop command")
			handleContainerStop()
		case "container.reconfigure":
			log.Println("Received container.reconfigure command")
			handleContainerReconfigure(msg, client)
		case "container.restart":
			log.Println("Received container.restart command")
			handleContainerRestart(msg, client)
		case "rcon":
			log.Println("Received RCON command")
			handleRconCommand(msg, client)
		case "uploads.configure":
			log.Println("Received uploads.configure command")
			handleUploadSettings(msg)
		case "reservation.end":
			log.Println("Received reservation.end command")
			handleReservationEnd(msg, client)
		default:
			log.Printf("Unknown message type: %s", baseMsg.Type)
		}
	}
}

func handleInitialConfig(msg []byte) {
	var configMsg struct {
		Type   string                 `json:"type"`
		Config boot.ReservationConfig `json:"config"`
	}
	if err := json.Unmarshal(msg, &configMsg); err != nil {
		log.Printf("Failed to parse initial config: %v", err)
		return
	}

	// Non-blocking send — if the channel already has a value (e.g., duplicate
	// message), we skip silently.
	select {
	case initialConfigCh <- configMsg.Config:
		log.Printf("Initial config queued for reservation #%d", configMsg.Config.ReservationNumber)
	default:
		log.Println("Initial config channel full, ignoring duplicate")
	}
}

func handleContainerStop() {
	containerID := ""
	if bootSeq != nil {
		bootSeq.StopRCONGateway()
		containerID = bootSeq.GetContainerID()
	}

	if containerID == "" {
		log.Println("No container to stop")
		return
	}

	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()

	if err := podmanClient.StopContainer(ctx, containerID); err != nil {
		log.Printf("Failed to stop container: %v", err)
	} else {
		log.Println("Container stopped successfully")
	}
}

func handleContainerReconfigure(msg []byte, client *websocket.Client) {
	// Parse the reconfigure message containing new reservation config
	var reconfigMsg struct {
		Type   string                 `json:"type"`
		Config boot.ReservationConfig `json:"config"`
	}
	if err := json.Unmarshal(msg, &reconfigMsg); err != nil {
		log.Printf("Failed to parse container.reconfigure message: %v", err)
		client.SendBootProgress("boot_failed", 0, fmt.Sprintf("Failed to parse reconfigure: %v", err))
		return
	}

	config := &reconfigMsg.Config

	// The backend has reassigned this agent; reconnects must authenticate as
	// the new reservation's instance.
	if config.InstanceID != "" && config.AuthToken != "" {
		if err := client.SetIdentity(config.InstanceID, config.AuthToken); err != nil {
			log.Printf("Warning: Failed to update reconnect identity: %v", err)
		}
	}

	previous := bootSeq

	// A boot still pulling the image continues for the new reservation.
	if previous != nil && previous.AdoptConfig(config) {
		log.Printf("Handed in-progress boot to reservation #%d", config.ReservationNumber)
		if err := previous.SaveConfig(); err != nil {
			log.Printf("Warning: Failed to save config: %v (agent may fail to reconnect after restart)", err)
		}
		return
	}

	log.Printf("Reconfiguring for reservation #%d", config.ReservationNumber)
	client.SendBootProgress("reconfiguring", 5, "Reconfiguring server for new reservation...")

	// Create new boot sequence with the received config
	next := boot.NewSequenceWithConfig(client, config)
	bootSeq = next

	// Save the new config to disk so agent can reconnect after restart
	if err := next.SaveConfig(); err != nil {
		log.Printf("Warning: Failed to save config: %v (agent may fail to reconnect after restart)", err)
	}

	var previousFinished <-chan struct{}
	if previous != nil {
		previousFinished = previous.Supersede()
	}
	priorReconfigure := reconfigureDone
	done := make(chan struct{})
	reconfigureDone = done

	go func() {
		defer close(done)
		if priorReconfigure != nil {
			<-priorReconfigure
		}
		if previous != nil {
			if previous.InProgress() {
				// Its container already started with the previous config. Let
				// that boot finish silently, then replace its container.
				log.Println("Waiting for the in-progress boot to finish before reconfiguring...")
				<-previousFinished
			}

			previous.StopRCONGateway()
			// Stop existing container (if any)
			if containerID := previous.GetContainerID(); containerID != "" {
				log.Println("Stopping existing container for reconfigure...")
				ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
				if err := podmanClient.StopContainer(ctx, containerID); err != nil {
					log.Printf("Failed to stop existing container: %v (continuing anyway)", err)
				}
				cancel()
			}
		}

		if next.Superseded() {
			return // A later reconfigure replaced this one before it started.
		}

		// Run reconfigure sequence (skips image pull since image is already present)
		if err := next.RunReconfigure(); err != nil {
			log.Printf("Reconfigure boot sequence failed: %v", err)
			if !next.Superseded() {
				client.SendBootProgress("boot_failed", 0, err.Error())
			}
		}
	}()
}

func handleContainerRestart(msg json.RawMessage, client *websocket.Client) {
	if bootSeq == nil || bootSeq.GetConfig() == nil {
		log.Println("No boot config available to restart container")
		client.SendBootProgress("boot_failed", 0, "Restart failed: missing boot config")
		return
	}

	bootSeq.StopRCONGateway()
	containerID := bootSeq.GetContainerID()
	if containerID != "" {
		client.SendBootProgress("restarting", 10, "Stopping TF2 server...")
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		if err := podmanClient.StopContainer(ctx, containerID); err != nil {
			log.Printf("Failed to stop container for restart: %v", err)
		}
		cancel()
	}

	// Apply updated config fields (e.g. regenerated passwords)
	cfg := bootSeq.GetConfig()
	var restartMsg struct {
		Config *struct {
			Password            string  `json:"password"`
			RCONPassword        string  `json:"rcon_password"`
			TVPassword          string  `json:"tv_password"`
			MOTDURL             string  `json:"motd_url"`
			ConfigFile          *string `json:"config_file"`
			EnableLogsTFUpload  *bool   `json:"enable_logs_tf_upload"`
			EnableDemosTFUpload *bool   `json:"enable_demos_tf_upload"`
			EnableMGELogsUpload *bool   `json:"enable_mge_logs_upload"`
		} `json:"config"`
	}
	if err := json.Unmarshal(msg, &restartMsg); err == nil && restartMsg.Config != nil {
		if restartMsg.Config.Password != "" {
			cfg.Password = restartMsg.Config.Password
		}
		if restartMsg.Config.RCONPassword != "" {
			cfg.RCONPassword = restartMsg.Config.RCONPassword
		}
		if restartMsg.Config.TVPassword != "" {
			cfg.TVPassword = restartMsg.Config.TVPassword
		}
		if restartMsg.Config.MOTDURL != "" {
			cfg.MOTDURL = restartMsg.Config.MOTDURL
		}
		if restartMsg.Config.ConfigFile != nil {
			cfg.ConfigFile = *restartMsg.Config.ConfigFile
		}
		if restartMsg.Config.EnableLogsTFUpload != nil {
			cfg.EnableLogsTFUpload = *restartMsg.Config.EnableLogsTFUpload
		}
		if restartMsg.Config.EnableDemosTFUpload != nil {
			cfg.EnableDemosTFUpload = *restartMsg.Config.EnableDemosTFUpload
		}
		if restartMsg.Config.EnableMGELogsUpload != nil {
			cfg.EnableMGELogsUpload = *restartMsg.Config.EnableMGELogsUpload
		}
		log.Println("Applied updated reservation settings from restart config")
	}

	client.SendBootProgress("restarting", 30, "Starting TF2 server...")

	bootSeq = boot.NewSequenceWithConfig(client, cfg)
	go func() {
		if err := bootSeq.RunReconfigure(); err != nil {
			log.Printf("Restart boot sequence failed: %v", err)
			client.SendBootProgress("boot_failed", 0, err.Error())
		}
	}()
}

func handleUploadSettings(msg json.RawMessage) {
	if bootSeq == nil {
		log.Println("Cannot configure uploads: boot sequence not available")
		return
	}

	var settingsMsg struct {
		LogsTF  bool  `json:"logs_tf"`
		DemosTF bool  `json:"demos_tf"`
		MGELogs *bool `json:"mge_logs"`
	}
	if err := json.Unmarshal(msg, &settingsMsg); err != nil {
		log.Printf("Failed to parse upload settings: %v", err)
		return
	}

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := bootSeq.ConfigureUploads(ctx, settingsMsg.LogsTF, settingsMsg.DemosTF, settingsMsg.MGELogs); err != nil {
		log.Printf("Failed to configure external uploads: %v", err)
		return
	}
	log.Printf("External uploads configured (logs.tf=%t, demos.tf=%t)", settingsMsg.LogsTF, settingsMsg.DemosTF)
}

func handleRconCommand(msg json.RawMessage, client *websocket.Client) {
	var rconMsg struct {
		CommandID string `json:"command_id"`
		Command   string `json:"command"`
	}
	if err := json.Unmarshal(msg, &rconMsg); err != nil || strings.TrimSpace(rconMsg.Command) == "" {
		log.Println("Invalid or empty RCON command")
		if rconMsg.CommandID != "" {
			_ = client.Send(map[string]interface{}{
				"type": "rcon_result", "command_id": rconMsg.CommandID,
				"error": "invalid or empty RCON command",
			})
		}
		return
	}

	containerID := ""
	rconPassword := ""
	if bootSeq != nil {
		containerID = bootSeq.GetContainerID()
		if cfg := bootSeq.GetConfig(); cfg != nil {
			rconPassword = cfg.RCONPassword
		}
	}

	if containerID == "" || rconPassword == "" {
		log.Println("Cannot execute RCON: container or config not available")
		if rconMsg.CommandID != "" {
			_ = client.Send(map[string]interface{}{
				"type": "rcon_result", "command_id": rconMsg.CommandID,
				"error": "container or configuration unavailable",
			})
		}
		return
	}

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	output, err := podmanClient.ExecInContainerWithOutput(ctx, containerID, []string{
		"/home/tf2/server/rcon",
		"-H", "127.0.0.1",
		"-p", "27015",
		"-P", rconPassword,
		rconMsg.Command,
	})
	if err != nil {
		log.Printf("RCON command failed: %v", err)
	} else {
		log.Printf("RCON command executed: %s", output)
	}
	if rconMsg.CommandID != "" {
		result := map[string]interface{}{
			"type": "rcon_result", "command_id": rconMsg.CommandID,
			"output": output,
		}
		if err != nil {
			result["error"] = err.Error()
		}
		if sendErr := client.Send(result); sendErr != nil {
			log.Printf("Failed to send correlated RCON result: %v", sendErr)
		}
	}
}

func runHeartbeat(client *websocket.Client, interval time.Duration) {
	ticker := time.NewTicker(interval)
	defer ticker.Stop()

	for range ticker.C {
		stats := sysinfo.Collect()
		extra := map[string]interface{}{
			"sysinfo": stats,
		}
		if digest := boot.RunningImageDigest(); digest != "" {
			extra["image_digest"] = digest
		}
		if err := client.SendStatus("running", stats.UptimeSec, extra); err != nil {
			log.Printf("Failed to send heartbeat: %v", err)
		}
	}
}

// Time to copy the logs out of the container and upload them.
const logUploadTime = 8 * time.Second

// endWait returns how long to wait for players to be kicked before the logs are
// copied. When the backend is about to delete this server, the wait gets
// shorter so that the upload still fits. A zero deadline means it is kept.
func endWait(now, deadline time.Time) time.Duration {
	const kickWait = 10 * time.Second
	if deadline.IsZero() {
		return kickWait
	}
	return max(0, min(kickWait, deadline.Add(-logUploadTime).Sub(now)))
}

func handleReservationEnd(msg []byte, client *websocket.Client) {
	var end struct {
		ReservationNumber int `json:"reservation_number"`
		// How long the backend waits for the report below before it deletes
		// this server. Zero when it keeps the server for another reservation.
		DeleteInSeconds int `json:"delete_in_seconds"`
	}
	if err := json.Unmarshal(msg, &end); err != nil {
		log.Printf("Failed to parse reservation.end message: %v", err)
	}
	var deadline time.Time
	if end.DeleteInSeconds > 0 {
		deadline = time.Now().Add(time.Duration(end.DeleteInSeconds) * time.Second)
	}
	// The backend deletes the server as soon as it gets this.
	report := func(err error) {
		message := map[string]interface{}{
			"type": "reservation.ended", "reservation_number": end.ReservationNumber,
		}
		if err != nil {
			message["error"] = err.Error()
		}
		if sendErr := client.Send(message); sendErr != nil {
			log.Printf("Failed to report the end of the reservation: %v", sendErr)
		}
	}

	containerID := ""
	rconPassword := ""
	var cfg *boot.ReservationConfig
	if bootSeq != nil {
		// Remote tools lose access before players are told the reservation ends.
		bootSeq.StopRCONGateway()
		containerID = bootSeq.GetContainerID()
		cfg = bootSeq.GetConfig()
		if cfg != nil {
			rconPassword = cfg.RCONPassword
		}
	}

	if containerID == "" || rconPassword == "" {
		log.Println("Cannot handle reservation.end: container or config not available")
		report(nil)
		return
	}

	// Trigger the plugin's end sequence via RCON
	ctx, cancel := context.WithTimeout(
		context.Background(), max(time.Second, endWait(time.Now(), deadline)),
	)
	defer cancel()

	err := podmanClient.ExecInContainer(ctx, containerID, []string{
		"/home/tf2/server/rcon",
		"-H", "127.0.0.1",
		"-p", "27015",
		"-P", rconPassword,
		"sm_reservation_ending",
	})
	if err != nil {
		log.Printf("Failed to execute sm_reservation_ending: %v", err)
	} else {
		log.Println("Reservation end triggered via plugin")
	}

	// Wait for kicks to complete
	time.Sleep(endWait(time.Now(), deadline))

	// Copy logs from container before stopping (container has --rm, filesystem
	// is lost on stop). The podman cp is a fast local operation.
	var logTmpDir string
	var copyErr error
	logSequence := bootSeq
	if cfg != nil && cfg.S3Config.Configured() && logSequence != nil {
		copyContext, copyCancel := context.WithTimeout(context.Background(), 30*time.Second)
		logTmpDir, copyErr = logSequence.CollectLogs(copyContext)
		copyCancel()
		if copyErr != nil {
			log.Printf("S3 log upload: failed to collect logs: %v", copyErr)
		}
	}

	upload := func() {
		uploadErr := copyErr
		if logTmpDir != "" {
			uploadContext, uploadCancel := context.WithTimeout(context.Background(), 2*time.Minute)
			defer uploadCancel()
			if uploadErr = logSequence.UploadCollectedLogs(uploadContext, logTmpDir); uploadErr != nil {
				log.Printf("S3 log upload failed: %v", uploadErr)
			}
		}
		report(uploadErr)
	}

	// Stopping the container can take 10 seconds, which a server about to be
	// deleted does not have.
	if !deadline.IsZero() {
		upload()
		handleContainerStop()
		return
	}

	// The server is kept: free it for the next reservation and upload in the
	// background.
	handleContainerStop()
	go upload()
}
