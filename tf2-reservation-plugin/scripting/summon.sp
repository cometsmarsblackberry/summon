/**
 * Summon - SourceMod Reservation Plugin
 *
 * Provides in-game reservation management for TF2 servers
 * Commands: !admin, !reservation, !res, !who, !end, !cancel,
 *           !changemap, !map, !config, !cfg, !restart, !command, !cmd, !rcon,
 *           !whitelist_id, !pause, !unpause
 *           On Mann vs. Machine maps: !mvm, !wave, !wave_start, !wave_restart,
 *           !addcash, !removecash, !collect_cash, !panic, !kill_tank,
 *           !mission
 */

#include <sourcemod>
#include <sdktools>
#include <ripext>

#pragma semicolon 1
#pragma newdecls required

#undef REQUIRE_PLUGIN
#include <logstf>
#include <demostf>
#define REQUIRE_PLUGIN

#define PLUGIN_VERSION "1.6.35"
#define PLUGIN_NAME "Summon"
#define PLAYER_UPDATE_INTERVAL 10.0
#define PLAYER_JOIN_REFRESH_DELAY 3.0
#define END_COUNTDOWN_SECONDS 10
#define OWNER_COMMAND_COOLDOWN 1.0
#define OWNER_COMMAND_CONFIG "configs/summon_owner_commands.cfg"
#define OWNER_WHITELIST_COMMAND "sm_whitelist_id"
// Every log receiver gets a copy of each log line, so their number is capped.
#define MAX_OWNER_LOG_ADDRESSES 4
// Owners may name a log receiver by host name.
// The engine would resolve the name on the game thread, and the address it
// used could differ from the one the checks saw. So Summon resolves the name
// in the background over DNS-over-HTTPS, checks the answer, and gives the
// engine only that address. Each resolver is tried when the one before it
// fails. A public resolver also cannot answer with names that only the host
// or its network knows.
#define MAX_LOG_HOST_LENGTH 253
#define MAX_LOG_HOST_LABEL_LENGTH 63
// Requests still running, including withdrawn ones, so that adding and
// removing a name in a loop cannot start an unbounded number of them.
#define MAX_LOG_HOST_LOOKUPS 8
#define LOG_HOST_LOOKUP_TIMEOUT 5
#define MAX_OWNER_PASSWORD_LENGTH 64
// The game log goes to every log receiver, so players' addresses are taken
// out of it. The lines as the game wrote them are kept in this SourceMod log,
// which only the operator's log archive collects.
#define PLAYER_ADDRESS_LOG "logs/summon_player_addresses.log"
#define MASKED_IPV4 "0.0.0.0"
#define MAX_GAME_LOG_LINE 1024
#define MAX_OWNER_COMMAND_NAME 64
#define MAX_OWNER_COMMAND_LINE 512
#define MAX_OWNER_COMMAND_RESPONSE 4096
// Longer single-line output goes to the console, like multi-line output.
#define MAX_CHAT_REPLY_LENGTH 190
// Owners type "exec <config>" out of habit. It is never forwarded to the
// native exec: a config is a command script, so that would grant every
// command in every reachable .cfg. It loads through !config's checks instead.
#define OWNER_CONFIG_COMMAND "exec"
// TF2 clamps tv_delay to 0-120 seconds. Owners may set whole seconds in that
// range, and OnPluginStart makes the engine announce every change.
#define OWNER_TV_DELAY_COMMAND "tv_delay"
#define MAX_OWNER_TV_DELAY 120
#define OWNER_COMMAND_RESULT_MARKER "SUMMON_OWNER_COMMAND_RESULT"
#define OWNER_CHEATS_COMMAND "sv_cheats"
// Summon answers "maps <substring>" itself, from the maps on disk and the map
// catalog. See ReplyOwnerMapList.
#define OWNER_MAPS_COMMAND "maps"
// IsSafeMapName's 64 characters and the terminator.
#define MAX_MAP_NAME_LENGTH 65
#define MAX_MAP_CATALOG_SIZE 2048
#define MAP_CATALOG_RETRY_DELAY 60.0
// The sv_allow_point_servercommand value that lets no map entity or script
// run server commands.
#define POINT_SERVERCOMMAND_DISALLOW "disallow"
// The engine's own SourceTV map-change protection lasts tv_delay plus 3
// seconds after a round ends. The SourceTV wait keeps the same margin.
#define STV_WAIT_MARGIN 3.0
// The config mismatch check waits for joining players to finish loading, and
// for the "Loaded config" chat line that follows a config load.
#define CONFIG_MISMATCH_JOIN_DELAY 30.0
#define CONFIG_MISMATCH_LOAD_DELAY 1.0
// Auto config switches from 6v6 to Highlander once both teams have this many
// players. In 6v6 one team often has 7 or more for a while, with subs or
// before teams are picked, but both teams rarely do.
#define AUTO_HIGHLANDER_TEAM_SIZE 7
// CTFGameRules m_nGameType values. KOTH maps are control point maps too.
#define TF_GAMETYPE_CTF 1
#define TF_GAMETYPE_CP 2
#define TF_GAMETYPE_ESCORT 3
#define TF_TEAM_RED 2
#define TF_TEAM_BLUE 3
// TF2 quits on a Mann vs. Machine map when the server has fewer slots than
// this, SourceTV's included. The slot count cannot change while it runs.
#define MVM_MIN_MAX_CLIENTS 32
// Mann vs. Machine lets in 10 players, and with 22 robots and SourceTV they
// fill the 33 slots.
#define OWNER_DEFENDERS_COMMAND "tf_mvm_defenders_team_size"
#define MAX_OWNER_DEFENDERS 10
#define MVM_JUMP_COMMAND "tf_mvm_jump_to_wave"
// The game gives no player more cash than this.
#define MAX_MVM_CASH 30000
// More than any tank or building has.
#define MVM_DESTROY_DAMAGE 10000000
// Opens the menu of the Bomb Path Picker plugin, which servers may not have.
#define MVM_BOMB_PATH_COMMAND "sm_bpp"
#define MVM_BOMB_PATH_MIDWAVE_CVAR "tf2_bpp_allow_midwave"
// Maps choose a random bomb path up to 5.6 seconds after a wave is won or the
// map is reset, which would replace a path picked before that.
#define MVM_BOMB_PATH_DELAY 6.0
// Custom MvM mission limits and paths (relative to tf/).
#define MVM_MAX_INVADERS 22
#define MVM_MAX_POPFILE_BYTES 1048576
// TF2 crashes at 2048.
#define MVM_MAX_ENTITIES 1900
#define MVM_MAX_RESTORE_RESTARTS 5
#define MVM_REV_ID_LEN 16
// Leaves room in a chat line for the reason a mission failed.
#define MAX_MVM_MISSION_NAME_LENGTH 65
#define MVM_POP_DIR "scripts/population"
#define MVM_FETCH_TIMEOUT 30
// Room for longer passwords than owners can set (64 characters), so that a
// password is never cut short to one the backend would accept.
#define MAX_REPORTED_PASSWORD_LENGTH 128

// ConVars - set by agent RCON at boot
ConVar g_cvOwnerSteamID;
ConVar g_cvOwnerName;
ConVar g_cvReservationNumber;
ConVar g_cvEndsAt;
ConVar g_cvBackendURL;
ConVar g_cvAPIKey;
// 1 when the reservation publishes the server's address. Without it, players
// connect through Steam's relays and the address stays hidden.
ConVar g_cvDirectConnect;

// The server and SourceTV passwords. Player updates report them, as owners
// and lobby sites can change them, so that the reservation page shows the
// passwords that work.
ConVar g_cvJoinPassword;
ConVar g_cvTVPassword;
Handle g_hPasswordReportTimer = INVALID_HANDLE;

// Forward
GlobalForward g_fwdOnMapChangeRequested;

// State
bool g_bEndCountdownActive = false;
Handle g_hEndTimer = INVALID_HANDLE;
Handle g_hPlayerUpdateTimer = INVALID_HANDLE;
Handle g_hExpiryTimer = INVALID_HANDLE;
int g_iEndCountdown = 0;
bool g_bExpiryKickDone = false;
float g_fLastOwnerCommand = 0.0;
// Engine time of the last command the agent's RCON gateway forwarded, or
// -1.0 before the first. Player updates report its age: the backend restarts
// the empty-server timer from it, as lobby sites poll the server over RCON
// while their lobby fills.
float g_fLastRconCommand = -1.0;
StringMap g_mOwnerCommandAllowlist;
int g_iOwnerCommandCount = 0;
// Log receivers added through owner commands, keyed by "ip:port".
StringMap g_mOwnerLogAddresses;
// Log receivers added by host name: "host:port" to the "ip:port" the engine
// was given, so that logaddress_del with the name removes that address.
StringMap g_mOwnerLogHosts;
// Host names being resolved for logaddress_add. Each takes one of the
// MAX_OWNER_LOG_ADDRESSES places until it has been answered. An answer whose
// lookup is no longer listed was withdrawn and adds nothing.
enum struct LogHostLookup
{
    int id;
    int resolver;
    int port;
    // The owner in game who asked, or 0.
    int userId;
    bool viaRcon;
    char host[MAX_LOG_HOST_LENGTH + 1];
    char actor[32];
}
ArrayList g_aLogHostLookups;
int g_iLastLogHostLookupId = 0;
int g_iLogHostLookupsRunning = 0;
// DNS-over-HTTPS JSON endpoints, in the order they are tried. Both take
// ?name=<host>&type=A.
char g_sLogHostResolvers[][] = {
    "https://dns.google/resolve",
    "https://cloudflare-dns.com/dns-query"
};
// Last labels of names that are never public. See IsSpecialUseLogHost.
char g_sSpecialUseLogHosts[][] = {
    "localhost", "local", "invalid", "test", "example",
    "onion", "alt", "arpa", "internal"
};
// Commands whose values the owner-command log leaves out.
char g_sOwnerSecretCommands[][] = {"sv_password", "sv_logsecret", "tv_password", "rcon_password"};
char g_sPlayerAddressLogPath[PLATFORM_MAX_PATH];
// Last config loaded through ExecuteConfig. Real configs need a league
// prefix, so "none" cannot collide with one.
char g_sCurrentConfig[64] = "none";

// Auto config: while g_bAutoConfig is set, Summon loads the league's config
// for each map's game mode itself, as 6v6 until g_bAutoHighlander is set.
// g_sAutoLeague is a league key of g_sAutoConfigs ("etf2l"), or empty until
// sm_config auto_<league> or the backend gives one. Any other config load
// turns Auto off; g_bAutoExecuting marks Auto's own.
bool g_bAutoConfig = false;
bool g_bAutoHighlander = false;
bool g_bAutoExecuting = false;
char g_sAutoLeague[16];

// Config mismatch warning. Both flags are cleared when the map or the config
// changes.
Handle g_hConfigMismatchTimer = INVALID_HANDLE;
bool g_bConfigMismatchChecked = false;
bool g_bConfigMismatchReadyChecked = false;

// SourceTV wait. g_fMatchLastLiveTime is 0.0 until a tournament match is seen
// live on the current map.
ConVar g_cvTournament;
ConVar g_cvTVDelayMapChangeProtect;
Handle g_hMatchStateTimer = INVALID_HANDLE;
float g_fMatchLastLiveTime = 0.0;
bool g_bSTVWaitActive = false;
Handle g_hSTVWaitTimer = INVALID_HANDLE;
int g_iSTVWaitStart = 0;
int g_iSTVWaitRemaining = 0;
char g_sSTVWaitMap[PLATFORM_MAX_PATH];

// Cheats safeguard. While g_bCheatsGuardActive is set, Summon holds
// sv_allow_point_servercommand at "disallow". g_sPointServerCommandRestore is
// the value it goes back to afterwards.
ConVar g_cvCheats;
ConVar g_cvPointServerCommand;
bool g_bCheatsGuardActive = false;
char g_sPointServerCommandRestore[32];

// The maps the reservation form offers, from the backend. Null until the
// first answer; a failed refresh keeps the previous list.
ArrayList g_aMapCatalog;
bool g_bMapCatalogRequestPending = false;
// Set once the catalog has been fetched, or found missing, since the map started.
bool g_bMapCatalogCurrent = false;
float g_fMapCatalogRetryAt = 0.0;

// Cash given with !addcash on this mission, less the cash taken with
// !removecash: what everyone on RED got, and by account, what a player got
// besides that. Below zero when more was taken than given.
int g_iMvMTeamCash = 0;
StringMap g_mMvMPlayerCash;
// Players who just joined RED and still have to get theirs.
bool g_bMvMCashPending[MAXPLAYERS + 1];
// Set while !wave changes the wave, which keeps the given and taken cash.
bool g_bMvMWaveJump = false;
// The player whose upgrade refund the game is handling, and whether it went
// through.
int g_iMvMRefundClient = 0;
bool g_bMvMRefunded = false;
// When the map is done choosing a bomb path itself.
float g_fMvMBombPathReadyAt = 0.0;

// Custom MvM mission state & independent guard.
ConVar g_cvMvMMaxInvaders;
bool g_bCustomMvMActive = false;
bool g_bCustomMvMGuardActive = false;
char g_sCustomMvMStatus[16] = "stock";
char g_sCustomMvMRevision[32];
char g_sCustomMvMExpectedName[MAX_MAP_NAME_LENGTH + 32];
// The name players see. Empty if the backend does not send one.
char g_sCustomMvMName[MAX_MVM_MISSION_NAME_LENGTH];
// The file name sent to players in place of the real one, and the mission it means.
char g_sCustomMvMShownFile[MAX_MVM_MISSION_NAME_LENGTH + 16];
char g_sCustomMvMShownMission[MAX_MAP_NAME_LENGTH + 32];
int g_iMvMMaxInvadersRestore;
int g_iCustomMvMRestoreSeq = -1; // 0 for automatic recovery, positive for a backend request.
int g_iCustomMvMRestoreRestarts = 0;
int g_iCustomMvMAckSeq = 0;
int g_iCustomMvMLastSeq = 0;
int g_iCustomMvMDownloadGen = 0;
char g_sCustomMvMError[256];
// The last mission that could not be loaded. Reported in place of the above,
// which stays with the mission that is still playing.
bool g_bCustomMvMLoadFailed = false;
char g_sCustomMvMFailedRevision[32];
char g_sCustomMvMFailedError[256];
Handle g_hCustomMvMVerifyTimer = INVALID_HANDLE;
Handle g_hCustomMvMWatchdogTimer = INVALID_HANDLE;

public Plugin myinfo = {
    name = PLUGIN_NAME,
    author = "",
    description = "TF2 server reservation management",
    version = PLUGIN_VERSION,
    url = ""
};

public APLRes AskPluginLoad2(Handle myself, bool late, char[] error, int err_max)
{
    g_fwdOnMapChangeRequested = new GlobalForward(
        "Summon_OnMapChangeRequested",
        ET_Event,
        Param_Cell,       // int client
        Param_String      // const char[] mapName
    );

    RegPluginLibrary("summon");
    return APLRes_Success;
}

public void OnPluginStart()
{
    // Create ConVars
    g_cvOwnerSteamID = CreateConVar("sm_reserve_owner", "", "Steam ID of reservation owner", FCVAR_PROTECTED);
    g_cvOwnerName = CreateConVar("sm_reserve_owner_name", "", "Display name of reservation owner", FCVAR_PROTECTED);
    g_cvReservationNumber = CreateConVar("sm_reserve_number", "0", "Reservation number", FCVAR_PROTECTED);
    g_cvEndsAt = CreateConVar("sm_reserve_ends_at", "0", "Unix timestamp when reservation ends", FCVAR_PROTECTED);
    g_cvBackendURL = CreateConVar("sm_reserve_backend_url", "", "Backend API URL", FCVAR_PROTECTED);
    g_cvAPIKey = CreateConVar("sm_reserve_api_key", "", "Internal API key", FCVAR_PROTECTED);
    g_cvDirectConnect = CreateConVar(
        "sm_reserve_direct_connect", "0",
        "1 when the reservation publishes the server's address",
        FCVAR_PROTECTED, true, 0.0, true, 1.0
    );

    // Register chat commands
    RegConsoleCmd("sm_reservation", Command_Reservation, "Show reservation info");
    RegConsoleCmd("sm_res", Command_Reservation, "Alias of sm_reservation");
    RegConsoleCmd("sm_pause", Command_Pause, "Pause the game");
    RegConsoleCmd("sm_unpause", Command_Unpause, "Unpause the game");
    RegConsoleCmd("sm_end", Command_End, "End the reservation");
    RegConsoleCmd("sm_cancel", Command_Cancel, "Cancel pending reservation end");
    RegConsoleCmd("sm_changemap", Command_Map, "Change the map (owner only)");
    RegConsoleCmd("sm_config", Command_Config, "Show the current config, or load one (owner only)");
    RegConsoleCmd("sm_cfg", Command_Config, "Alias of sm_config");
    RegConsoleCmd("sm_restart", Command_Restart, "Restart tournament/game/round (owner only)");

    // Mann vs. Machine
    LoadTranslations("common.phrases");
    g_mMvMPlayerCash = new StringMap();
    RegConsoleCmd("sm_mvm", Command_MvMMenu, "Open the Mann vs. Machine menu (owner only)");
    RegConsoleCmd("sm_wave", Command_MvMWave, "Change to a wave of the mission (owner only)");
    RegConsoleCmd("sm_wave_start", Command_MvMWaveStart, "Start the next wave now (owner only)");
    RegConsoleCmd("sm_wave_restart", Command_MvMWaveRestart, "Restart the current wave (owner only)");
    RegConsoleCmd("sm_addcash", Command_MvMAddCash, "Give cash to a player or everyone on RED (owner only)");
    RegConsoleCmd("sm_removecash", Command_MvMRemoveCash, "Take cash from a player or everyone on RED (owner only)");
    RegConsoleCmd("sm_collect_cash", Command_MvMCollectCash, "Collect all cash on the map (owner only)");
    RegConsoleCmd("sm_panic", Command_MvMPanic, "Destroy all robots and tanks on the map (owner only)");
    RegConsoleCmd("sm_kill_tank", Command_MvMKillTank, "List the tanks, or destroy one (owner only)");
    RegConsoleCmd("sm_mission", Command_MvMMission, "Change the map's mission (owner only)");
    RegServerCmd("sm_summon_wave_jump_done", Command_MvMWaveJumpDone, "Used by sm_wave");
    RegServerCmd("sm_summon_mvm_sync", Command_MvMSync, "Trigger an immediate backend sync for custom MvM missions");
    g_cvMvMMaxInvaders = FindConVar("tf_mvm_max_invaders");
    if (g_cvMvMMaxInvaders != null)
        g_cvMvMMaxInvaders.AddChangeHook(ConVar_MvMMaxInvaders);
    if (!HookEventEx("teamplay_round_start", Event_MvMRoundStart)
        || !HookEventEx("mvm_reset_stats", Event_MvMResetStats)
        || !HookEventEx("player_team", Event_MvMPlayerTeam)
        || !HookEventEx("player_spawn", Event_MvMPlayerSpawn))
    {
        LogError("[summon] Mann vs. Machine events not found; cash changed with !addcash or !removecash may not last");
    }
    HookEventEx("mvm_wave_complete", Event_MvMWaveComplete, EventHookMode_PostNoCopy);
    AddCommandListener(Listener_MvMJoinTeam, "jointeam");
    AddCommandListener(Listener_MvMJoinTeam, "autoteam");

    RegAdminCmd(
        "sm_summon_reload_owner_commands",
        Command_ReloadOwnerCommands,
        ADMFLAG_CONFIG,
        "Reload Summon's reservation-owner command allowlist"
    );

    LoadOwnerCommandAllowlist();
    g_mOwnerLogAddresses = new StringMap();
    g_mOwnerLogHosts = new StringMap();
    g_aLogHostLookups = new ArrayList(sizeof(LogHostLookup));

    BuildPath(Path_SM, g_sPlayerAddressLogPath, sizeof(g_sPlayerAddressLogPath), PLAYER_ADDRESS_LOG);
    AddGameLogHook(GameLog_MaskPlayerAddresses);

    // tv_delay is not a notify ConVar, so the engine tells nobody when it
    // changes, and players cannot see who watches SourceTV. With the flag,
    // every change is announced in chat, whether it comes from an owner
    // command or a config, so a shorter delay cannot go unnoticed.
    ConVar tvDelay = FindConVar("tv_delay");
    if (tvDelay == null)
    {
        LogError("[summon] tv_delay not found; SourceTV delay changes will not be announced");
    }
    else
    {
        tvDelay.Flags |= FCVAR_NOTIFY;
    }

    g_cvJoinPassword = FindConVar("sv_password");
    g_cvTVPassword = FindConVar("tv_password");
    if (g_cvJoinPassword == null || g_cvTVPassword == null)
    {
        LogError("[summon] sv_password or tv_password not found; the reservation page will not show password changes");
    }
    else
    {
        g_cvJoinPassword.AddChangeHook(ConVar_PasswordChanged);
        g_cvTVPassword.AddChangeHook(ConVar_PasswordChanged);
    }

    g_cvTournament = FindConVar("mp_tournament");

    if (!HookEventEx("tournament_stateupdate", Event_TournamentStateUpdate))
    {
        LogError("[summon] tournament_stateupdate not found; config mismatches will not be reported at ready-up");
    }

    // League configs turn on the engine's map-change protection. It refuses
    // every map change for tv_delay + 3 seconds after a round ends, even when
    // nobody watches SourceTV. Summon's SourceTV wait replaces it.
    g_cvTVDelayMapChangeProtect = FindConVar("tv_delaymapchange_protect");
    if (g_cvTVDelayMapChangeProtect == null)
    {
        LogError("[summon] tv_delaymapchange_protect not found; configs may block map changes after each round");
    }
    else
    {
        g_cvTVDelayMapChangeProtect.AddChangeHook(ConVar_TVDelayMapChangeProtect);
        if (!IsRGLQoLLoaded())
            DisableTVDelayMapChangeProtect();
    }

    // With cheats on, every player can create entities and fire their inputs.
    // A point_servercommand entity, or a script that calls
    // SendToServerConsole, then runs any server command for them, including
    // the ones owners are not allowed. sv_allow_point_servercommand gates
    // both, so Summon keeps them off while cheats are on.
    g_cvCheats = FindConVar(OWNER_CHEATS_COMMAND);
    g_cvPointServerCommand = FindConVar("sv_allow_point_servercommand");
    if (!IsCheatsGuardAvailable())
    {
        LogError("[summon] sv_cheats or sv_allow_point_servercommand not found; owners cannot change sv_cheats");
    }
    else
    {
        g_cvCheats.AddChangeHook(ConVar_Cheats);
        g_cvPointServerCommand.AddChangeHook(ConVar_PointServerCommand);
        if (g_cvCheats.BoolValue)
            StartCheatsGuard();
    }

    if (CommandExists("sm_command"))
    {
        // A shared Reg*Cmd name can execute multiple plugin callbacks. Do not
        // offer the fallback alias if another plugin already owns it.
        LogError("[summon] sm_command is already registered; Summon's !command entry point disabled");
    }
    else
    {
        RegConsoleCmd("sm_command", Command_OwnerServerCommand, "Run an allowed server command (owner only)");
    }

    if (CommandExists("sm_cmd"))
    {
        LogError("[summon] sm_cmd is already registered; owner command alias disabled");
    }
    else
    {
        RegConsoleCmd("sm_cmd", Command_OwnerServerCommand, "Alias of sm_command");
    }

    // Preserve the familiar !rcon syntax without granting owners access to
    // SourceMod's unrestricted sm_rcon implementation.
    if (!AddCommandListener(Listener_OwnerRcon, "sm_rcon"))
    {
        LogError("[summon] Failed to register sm_rcon command listener; owners can still use !command or !cmd");
    }

    // These names are registered by SourceMod. Listen instead of registering
    // duplicate callbacks so callers with stock access retain stock behavior.
    if (!AddCommandListener(Listener_OwnerAdmin, "sm_admin"))
    {
        LogError("[summon] Failed to register sm_admin command listener; owner menu alias disabled");
    }
    if (!AddCommandListener(Listener_ReservationWho, "sm_who"))
    {
        LogError("[summon] Failed to register sm_who command listener; reservation info alias disabled");
    }
    if (!AddCommandListener(Listener_OwnerMap, "sm_map"))
    {
        LogError("[summon] Failed to register sm_map command listener; owners must use !changemap");
    }

    // The Whitelist Downloader plugin registers these two names for every
    // player, and checks neither who runs them nor the ID.
    bool isWhitelistGuarded = AddCommandListener(Listener_WhitelistId, OWNER_WHITELIST_COMMAND);
    if (!AddCommandListener(Listener_WhitelistId, "tftrue_whitelist_id") || !isWhitelistGuarded)
    {
        LogError("[summon] Failed to register whitelist command listeners; every player can load a whitelist");
    }

    // Register RCON commands (called by agent)
    RegServerCmd("sm_reservation_warning", Command_ReservationWarning);
    RegServerCmd("sm_reservation_ending", Command_ReservationEnding);
    RegServerCmd(
        "sm_summon_owner_command",
        Command_ServerOwnerCommand,
        "Run one restricted reservation-owner command for the web console"
    );
    RegServerCmd(
        "sm_summon_rcon_command",
        Command_ServerRconCommand,
        "Run one restricted reservation-owner command for the agent's RCON gateway, without the cooldown"
    );

    // changelevel only runs as a server command: from the console, RCON,
    // owner commands, and ForceChangeLevel.
    RegServerCmd("changelevel", Command_Changelevel);
    RegServerCmd(
        "stopchangelevel",
        Command_StopChangelevel,
        "Cancel a map change that is waiting for SourceTV viewers"
    );
    LogMessage("[summon] Plugin loaded v%s", PLUGIN_VERSION);
}

public void OnAllPluginsLoaded()
{
    if (!CommandExists("sm_rcon"))
    {
        LogError("[summon] sm_rcon is not registered; owners must use !command or !cmd");
    }
    if (!CommandExists("sm_admin"))
    {
        LogError("[summon] sm_admin is not registered; owner menu alias unavailable");
    }
    if (!CommandExists("sm_who"))
    {
        LogError("[summon] sm_who is not registered; reservation info alias unavailable");
    }
    if (!CommandExists("sm_map"))
    {
        LogError("[summon] sm_map is not registered; owners must use !changemap");
    }
}

// ============================================================================
// Player Tracking
// ============================================================================

public void OnMapEnd()
{
    // TIMER_FLAG_NO_MAPCHANGE auto-kills these timers on map change,
    // so reset handles to avoid invalid-handle errors in OnMapStart.
    g_hPlayerUpdateTimer = INVALID_HANDLE;
    g_hExpiryTimer = INVALID_HANDLE;
    g_hMatchStateTimer = INVALID_HANDLE;
    g_hSTVWaitTimer = INVALID_HANDLE;
    g_bSTVWaitActive = false;
    g_hConfigMismatchTimer = INVALID_HANDLE;
    g_hCustomMvMVerifyTimer = INVALID_HANDLE;
    g_hCustomMvMWatchdogTimer = INVALID_HANDLE;
    g_iCustomMvMDownloadGen++;
    CleanupCustomMvMFiles();
}

public void OnMapInit(const char[] mapName)
{
    // The previous map's entities and scripts are gone and this map's have
    // not been created yet.
    ResetCustomMvMState();
    if (g_bCheatsGuardActive && !g_cvCheats.BoolValue)
        StopCheatsGuard();
}

public void OnMapStart()
{
    // Start periodic player updates for live ping/connect times.
    if (g_hPlayerUpdateTimer != INVALID_HANDLE)
    {
        KillTimer(g_hPlayerUpdateTimer);
    }
    g_hPlayerUpdateTimer = CreateTimer(PLAYER_UPDATE_INTERVAL, Timer_PeriodicPlayerUpdate, _, TIMER_REPEAT | TIMER_FLAG_NO_MAPCHANGE);

    // Start expiry countdown timer (1-second tick)
    if (g_hExpiryTimer != INVALID_HANDLE)
    {
        KillTimer(g_hExpiryTimer);
    }
    g_bExpiryKickDone = false;
    g_hExpiryTimer = CreateTimer(1.0, Timer_ExpiryCheck, _, TIMER_REPEAT | TIMER_FLAG_NO_MAPCHANGE);

    if (g_hMatchStateTimer != INVALID_HANDLE)
    {
        KillTimer(g_hMatchStateTimer);
    }
    g_fMatchLastLiveTime = 0.0;
    g_hMatchStateTimer = CreateTimer(1.0, Timer_MatchState, _, TIMER_REPEAT | TIMER_FLAG_NO_MAPCHANGE);

    // The loaded config may not suit the new map. The check runs once
    // players have joined.
    g_bConfigMismatchChecked = false;
    g_bConfigMismatchReadyChecked = false;

    // Report the new map before players finish loading it, so the MOTD they
    // are shown already has it.
    SendPlayerUpdate();

    // Admins may have changed the catalog since the last map.
    g_bMapCatalogCurrent = false;
    RequestMapCatalog();

    ClearMvMCash();
    CleanupCustomMvMFiles();
    g_fMvMBombPathReadyAt = 0.0;
}

public void OnConfigsExecuted()
{
    // After the map's own configs, which an RGL config's servercfgfile adds
    // to, so Auto's config is the one that stays.
    if (g_bAutoConfig)
        ApplyAutoConfig(false);
}

public void OnClientPostAdminCheck(int client)
{
    if (IsFakeClient(client))
        return;

    SendPlayerUpdate();
    CreateTimer(PLAYER_JOIN_REFRESH_DELAY, Timer_SendPlayerUpdate, _, TIMER_FLAG_NO_MAPCHANGE);

    // Players rejoin after every map change, so this also covers a config
    // that no longer suits the map, and one loaded while the server was empty.
    if (!g_bConfigMismatchChecked && g_hConfigMismatchTimer == INVALID_HANDLE)
        ScheduleConfigMismatchCheck(CONFIG_MISMATCH_JOIN_DELAY);
}

public void OnClientDisconnect(int client)
{
    if (IsFakeClient(client))
        return;

    // Delay so disconnecting player is already gone from the count
    CreateTimer(0.1, Timer_SendPlayerUpdate);
}

public Action Timer_SendPlayerUpdate(Handle timer)
{
    SendPlayerUpdate();
    return Plugin_Stop;
}

public Action Timer_PeriodicPlayerUpdate(Handle timer)
{
    SendPlayerUpdate();
    // The agent sets the backend ConVars after the first map has started, so
    // the first request is usually made from here.
    RequestMapCatalog();
    return Plugin_Continue;
}

int GetDisplayPing(int client)
{
    float latency = GetClientAvgLatency(client, NetFlow_Both);
    if (latency < 0.0)
    {
        latency = GetClientLatency(client, NetFlow_Both);
    }

    if (latency < 0.0)
    {
        return -1;
    }

    int ping = RoundToNearest(latency * 1000.0);
    if (ping < 0)
    {
        return -1;
    }

    return ping;
}

void SendPlayerUpdate()
{
    char backendURL[256];
    char apiKey[64];

    g_cvBackendURL.GetString(backendURL, sizeof(backendURL));
    g_cvAPIKey.GetString(apiKey, sizeof(apiKey));

    int reservationNumber = g_cvReservationNumber.IntValue;

    if (strlen(backendURL) == 0 || strlen(apiKey) == 0 || reservationNumber == 0)
        return;

    // Build player list
    JSONArray playersArr = new JSONArray();
    int playerCount = 0;

    for (int i = 1; i <= MaxClients; i++)
    {
        if (!IsClientInGame(i) || IsFakeClient(i))
            continue;

        char name[64];
        char steamId[32];

        GetClientName(i, name, sizeof(name));
        if (!GetClientAuthId(i, AuthId_SteamID64, steamId, sizeof(steamId)))
            continue;

        float connectTime = GetClientTime(i);
        int ping = GetDisplayPing(i);

        JSONObject player = new JSONObject();
        player.SetString("name", name);
        player.SetString("steam_id", steamId);
        player.SetInt("connect_time", RoundToNearest(connectTime));
        player.SetInt("ping", ping);
        playersArr.Push(player);
        delete player;

        playerCount++;
    }

    char mapName[PLATFORM_MAX_PATH];
    GetCurrentMap(mapName, sizeof(mapName));

    // Build payload
    JSONObject body = new JSONObject();
    body.SetInt("player_count", playerCount);
    body.Set("players", playersArr);
    delete playersArr;
    body.SetString("map", mapName);
    // The backend stores no config as an empty string.
    if (StrEqual(g_sCurrentConfig, "none"))
        body.SetString("config_file", "");
    else
        body.SetString("config_file", g_sCurrentConfig);
    body.SetBool("auto_config", g_bAutoConfig);
    if (g_fLastRconCommand >= 0.0)
        body.SetInt("rcon_idle_seconds", RoundToFloor(GetEngineTime() - g_fLastRconCommand));
    AddPasswordToPlayerUpdate(body, "password", g_cvJoinPassword);
    AddPasswordToPlayerUpdate(body, "tv_password", g_cvTVPassword);

    // Custom MvM mission telemetry.
    bool isMvM = IsMannVsMachine() && GetMvMResource() != -1;
    body.SetBool("mvm_mode", isMvM);
    if (isMvM)
    {
        char currentPop[MAX_MAP_NAME_LENGTH];
        GetCurrentMvMMission(currentPop, sizeof(currentPop));
        body.SetString("mvm_popfile", currentPop);
        body.SetInt("mvm_wave", GetMvMWave());
        body.SetInt("mvm_max_waves", GetMvMWaveTotal());
        body.SetBool("mvm_between_waves", !IsMvMWaveRunning());
    }
    if (g_bCustomMvMLoadFailed)
        AddCustomMvMToPlayerUpdate(body, g_sCustomMvMFailedRevision, "failed", g_sCustomMvMFailedError);
    else
        AddCustomMvMToPlayerUpdate(body, g_sCustomMvMRevision, g_sCustomMvMStatus, g_sCustomMvMError);
    body.SetInt("mvm_ack_seq", g_iCustomMvMAckSeq);

    // Send HTTP POST
    char url[512];
    Format(url, sizeof(url), "%s/internal/reservations/%d/players", backendURL, reservationNumber);

    HTTPRequest request = new HTTPRequest(url);
    request.SetHeader("X-API-Key", apiKey);
    request.SetHeader("Content-Type", "application/json");
    request.Post(body, OnPlayerUpdateResponse);
    delete body;
}

void AddCustomMvMToPlayerUpdate(JSONObject body, const char[] revision, const char[] statusValue, const char[] error)
{
    if (revision[0] != '\0')
        body.SetString("mvm_custom_revision", revision);
    body.SetString("mvm_custom_status", statusValue);
    if (error[0] != '\0')
        body.SetString("mvm_custom_error", error);
}

void AddPasswordToPlayerUpdate(JSONObject body, const char[] key, ConVar password)
{
    if (password == null)
        return;

    char value[MAX_REPORTED_PASSWORD_LENGTH];
    password.GetString(value, sizeof(value));
    body.SetString(key, value);
}

public void ConVar_PasswordChanged(ConVar convar, const char[] oldValue, const char[] newValue)
{
    // One report covers both passwords, and every change made before it.
    if (StrEqual(oldValue, newValue) || g_hPasswordReportTimer != INVALID_HANDLE)
        return;

    g_hPasswordReportTimer = CreateTimer(0.1, Timer_ReportPasswords);
}

public Action Timer_ReportPasswords(Handle timer)
{
    g_hPasswordReportTimer = INVALID_HANDLE;
    SendPlayerUpdate();
    return Plugin_Stop;
}

public void OnPlayerUpdateResponse(HTTPResponse response, any data, const char[] error)
{
    if (strlen(error) > 0)
    {
        LogError("[summon] Failed to send player update: %s", error);
        return;
    }

    if (response.Status != HTTPStatus_OK)
    {
        LogError("[summon] Backend returned HTTP %d for player update", response.Status);
        return;
    }

    // The backend names the league of the server's region, so owners can
    // turn Auto on in game. A league from sm_config auto_<league> stays.
    // The response frees its JSON.
    JSONObject reply = view_as<JSONObject>(response.Data);
    if (reply == null)
        return;

    if (g_sAutoLeague[0] == '\0' && reply.HasKey("auto_league"))
    {
        char league[sizeof(g_sAutoLeague)];
        if (reply.GetString("auto_league", league, sizeof(league)) && IsAutoConfigLeague(league))
            strcopy(g_sAutoLeague, sizeof(g_sAutoLeague), league);
    }

    if (reply.HasKey("mvm_mission") && !reply.IsNull("mvm_mission"))
    {
        JSONObject directive = view_as<JSONObject>(reply.Get("mvm_mission"));
        if (directive != null)
        {
            HandleCustomMvMDirective(directive);
            delete directive;
        }
    }
}

// ============================================================================
// Map Catalog
// ============================================================================

// The request runs in the background, so it never delays the server.
void RequestMapCatalog()
{
    if (g_bMapCatalogRequestPending
        || g_bMapCatalogCurrent
        || GetEngineTime() < g_fMapCatalogRetryAt)
        return;

    char backendURL[256];
    char apiKey[64];
    g_cvBackendURL.GetString(backendURL, sizeof(backendURL));
    g_cvAPIKey.GetString(apiKey, sizeof(apiKey));
    int reservationNumber = g_cvReservationNumber.IntValue;
    if (strlen(backendURL) == 0 || strlen(apiKey) == 0 || reservationNumber == 0)
        return;

    char url[512];
    Format(url, sizeof(url), "%s/internal/reservations/%d/maps", backendURL, reservationNumber);

    HTTPRequest request = new HTTPRequest(url);
    request.SetHeader("X-API-Key", apiKey);
    request.Get(OnMapCatalogResponse);
    g_bMapCatalogRequestPending = true;
}

public void OnMapCatalogResponse(HTTPResponse response, any data, const char[] error)
{
    g_bMapCatalogRequestPending = false;
    // Set first, so a response that cannot be read is also retried later.
    g_fMapCatalogRetryAt = GetEngineTime() + MAP_CATALOG_RETRY_DELAY;

    if (strlen(error) > 0)
    {
        LogError("[summon] Failed to fetch the map catalog: %s", error);
        return;
    }

    // A backend older than the catalog. Try again after the next map change.
    if (response.Status == HTTPStatus_NotFound)
    {
        g_bMapCatalogCurrent = true;
        return;
    }

    if (response.Status != HTTPStatus_OK)
    {
        LogError("[summon] Backend returned HTTP %d for the map catalog", response.Status);
        return;
    }

    // The response frees its JSON; values taken from it must be freed here.
    JSONObject reply = view_as<JSONObject>(response.Data);
    if (reply == null || !reply.HasKey("maps"))
    {
        LogError("[summon] The map catalog response has no map list");
        return;
    }

    JSONArray maps = view_as<JSONArray>(reply.Get("maps"));
    ArrayList catalog = new ArrayList(ByteCountToCells(MAX_MAP_NAME_LENGTH));
    // Read into a larger buffer, so a longer name fails IsSafeMapName instead
    // of being cut to a valid one.
    char name[PLATFORM_MAX_PATH];
    int count = maps.Length;
    for (int i = 0; i < count && catalog.Length < MAX_MAP_CATALOG_SIZE; i++)
    {
        if (maps.GetString(i, name, sizeof(name)) && IsSafeMapName(name))
            catalog.PushString(name);
    }
    delete maps;

    delete g_aMapCatalog;
    g_aMapCatalog = catalog;
    g_bMapCatalogCurrent = true;
}

// The engine's maps command lists only the maps on disk, and this server
// keeps few: it downloads a map from FastDL when it changes to one. Lobby
// sites check a server with "maps *" before they use it, so the reply adds
// the maps the reservation form offers, every one of which the server can
// download. Every line is in the engine's format, even for a map that is not
// on disk yet, because that is what the sites read. Client 0 is the server
// console, which RCON reads.
void ReplyOwnerMapList(int client, const char[] substring)
{
    // The engine prints nothing for an empty substring.
    if (substring[0] == '\0')
        return;

    ArrayList names = CollectOwnerMapNames(substring);
    if (names.Length > 0)
        PrintOwnerOutputLine(client, "-------------");

    char name[MAX_MAP_NAME_LENGTH];
    char line[MAX_MAP_NAME_LENGTH + 32];
    for (int i = 0; i < names.Length; i++)
    {
        names.GetString(i, name, sizeof(name));
        Format(line, sizeof(line), "PENDING:   (fs) %s", name);
        PrintOwnerOutputLine(client, line);
    }
    delete names;
}

void PrintOwnerOutputLine(int client, const char[] line)
{
    if (client == 0)
        PrintToServer("%s", line);
    else if (IsClientInGame(client))
        PrintToConsole(client, "%s", line);
}

// The maps on disk and in the catalog whose names contain the substring,
// ignoring case, or every one for "*" as in the engine. Sorted, without
// duplicates.
ArrayList CollectOwnerMapNames(const char[] substring)
{
    ArrayList names = new ArrayList(ByteCountToCells(MAX_MAP_NAME_LENGTH));
    StringMap seen = new StringMap();
    bool everyMap = substring[0] == '*';

    // Through the game's file system, so maps in every search path count, as
    // they do for the engine.
    DirectoryListing directory = OpenDirectory("maps", true);
    if (directory != null)
    {
        char entry[PLATFORM_MAX_PATH];
        FileType type;
        while (directory.GetNext(entry, sizeof(entry), type))
        {
            int length = strlen(entry);
            if (type != FileType_File || length <= 4 || !StrEqual(entry[length - 4], ".bsp"))
                continue;
            entry[length - 4] = '\0';
            AddOwnerMapName(names, seen, entry, substring, everyMap);
        }
        delete directory;
    }

    if (g_aMapCatalog != null)
    {
        char name[MAX_MAP_NAME_LENGTH];
        for (int i = 0; i < g_aMapCatalog.Length; i++)
        {
            g_aMapCatalog.GetString(i, name, sizeof(name));
            AddOwnerMapName(names, seen, name, substring, everyMap);
        }
    }

    delete seen;
    names.SortCustom(SortMapNames);
    return names;
}

void AddOwnerMapName(
    ArrayList names,
    StringMap seen,
    const char[] name,
    const char[] substring,
    bool everyMap
)
{
    if (!IsSafeMapName(name))
        return;
    if (!everyMap && StrContains(name, substring, false) == -1)
        return;
    // SetValue refuses a name that is already there.
    if (seen.SetValue(name, true, false))
        names.PushString(name);
}

public int SortMapNames(int index1, int index2, Handle array, Handle hndl)
{
    ArrayList names = view_as<ArrayList>(array);
    char first[MAX_MAP_NAME_LENGTH];
    char second[MAX_MAP_NAME_LENGTH];
    names.GetString(index1, first, sizeof(first));
    names.GetString(index2, second, sizeof(second));
    return strcmp(first, second, false);
}

bool IsOwnerMapListing(const char[] operation, int valueArgumentCount)
{
    // Without a substring, the engine prints its usage.
    return valueArgumentCount == 1 && StrEqual(operation, OWNER_MAPS_COMMAND);
}

// ============================================================================
// Helper Functions
// ============================================================================

bool IsOwner(int client)
{
    if (client < 1 || client > MaxClients || !IsClientConnected(client) || !IsClientInGame(client) || IsFakeClient(client))
        return false;

    char clientSteamID[32];
    char ownerSteamID[32];

    if (!GetClientAuthId(client, AuthId_SteamID64, clientSteamID, sizeof(clientSteamID)))
    {
        return false;
    }

    g_cvOwnerSteamID.GetString(ownerSteamID, sizeof(ownerSteamID));

    if (ownerSteamID[0] == '\0')
        return false;

    return StrEqual(clientSteamID, ownerSteamID, false);
}

bool ReservationAllowsOwnerServerCommands()
{
    return g_cvReservationNumber.IntValue > 0
        && !g_bExpiryKickDone
        && GetTimeRemaining() > 0;
}

int GetTimeRemaining()
{
    int endsAt = g_cvEndsAt.IntValue;
    int now = GetTime();
    return endsAt - now;
}

void FormatTimeRemaining(int seconds, char[] buffer, int bufferSize)
{
    if (seconds <= 0)
    {
        Format(buffer, bufferSize, "expired");
        return;
    }

    int hours = seconds / 3600;
    int minutes = (seconds % 3600) / 60;

    if (hours > 0)
    {
        Format(buffer, bufferSize, "%d hour%s %d minute%s",
            hours, hours == 1 ? "" : "s",
            minutes, minutes == 1 ? "" : "s");
    }
    else
    {
        Format(buffer, bufferSize, "%d minute%s", minutes, minutes == 1 ? "" : "s");
    }
}

bool NormalizeOwnerCommandName(char[] command)
{
    int length = strlen(command);
    if (length <= 0 || length >= MAX_OWNER_COMMAND_NAME)
        return false;

    for (int i = 0; i < length; i++)
    {
        int character = command[i];
        bool isLetter = (character >= 'a' && character <= 'z')
            || (character >= 'A' && character <= 'Z');
        bool isDigit = character >= '0' && character <= '9';

        // Source/SourceMod command and CVAR identifiers use this character
        // set. Keeping config keys to one token makes exact matching
        // unambiguous and prevents the allowlist itself becoming a command
        // line.
        if (!isLetter && !isDigit && character != '_')
            return false;

        command[i] = CharToLower(character);
    }

    return true;
}

void ReplaceOwnerCommandAllowlist(StringMap replacement)
{
    delete g_mOwnerCommandAllowlist;
    g_mOwnerCommandAllowlist = replacement;
    g_iOwnerCommandCount = replacement.Size;
}

bool LoadOwnerCommandAllowlist()
{
    char path[PLATFORM_MAX_PATH];
    BuildPath(Path_SM, path, sizeof(path), OWNER_COMMAND_CONFIG);

    StringMap replacement = new StringMap();
    KeyValues config = new KeyValues("SummonOwnerCommands");
    if (!config.ImportFromFile(path))
    {
        delete config;
        ReplaceOwnerCommandAllowlist(replacement);
        LogError("[summon] Could not read owner command allowlist at %s; owner command access disabled", path);
        return false;
    }

    char rootName[64];
    config.GetSectionName(rootName, sizeof(rootName));
    if (!StrEqual(rootName, "SummonOwnerCommands"))
    {
        delete config;
        ReplaceOwnerCommandAllowlist(replacement);
        LogError("[summon] Invalid root in %s; expected SummonOwnerCommands and disabled owner command access", path);
        return false;
    }

    bool valid = true;
    if (config.GotoFirstSubKey())
    {
        do
        {
            char command[256];
            if (!config.GetSectionName(command, sizeof(command)) || !NormalizeOwnerCommandName(command))
            {
                valid = false;
                LogError("[summon] Invalid command name in %s", path);
                break;
            }

            if (!replacement.SetValue(command, 1, false))
            {
                valid = false;
                LogError("[summon] Duplicate command name in %s: %s", path, command);
                break;
            }
        }
        while (config.GotoNextKey());
    }

    delete config;

    if (!valid || replacement.Size == 0)
    {
        delete replacement;
        replacement = new StringMap();
        ReplaceOwnerCommandAllowlist(replacement);
        LogError("[summon] Owner command allowlist is invalid or empty; owner command access disabled");
        return false;
    }

    ReplaceOwnerCommandAllowlist(replacement);
    LogMessage("[summon] Loaded %d reservation-owner commands from %s", g_iOwnerCommandCount, path);
    return true;
}

public Action Command_ReloadOwnerCommands(int client, int args)
{
    if (LoadOwnerCommandAllowlist())
    {
        ReplyToCommand(client, "[SM] Loaded %d reservation-owner commands.", g_iOwnerCommandCount);
    }
    else
    {
        ReplyToCommand(client, "[SM] Owner command allowlist was not loaded; access is disabled. See the SourceMod log.");
    }

    return Plugin_Handled;
}

bool IsSafeOwnerCommandLine(const char[] commandLine)
{
    for (int i = 0; commandLine[i] != '\0'; i++)
    {
        int character = commandLine[i];

        // The Source command buffer treats semicolons and line breaks as
        // command separators. Reject all controls as well so one allowlisted
        // command can never be used to append a second command or forge logs.
        if (character == ';' || (character > 0 && character < 32) || character == 127)
            return false;
    }

    return true;
}

bool IsSafeTournamentWhitelistPath(const char[] path)
{
    int length = strlen(path);

    // An empty value removes the active whitelist. Non-empty values must stay
    // inside cfg, use a plain portable filename, and already exist in the
    // game's filesystem search path.
    if (length == 0)
        return true;

    if (length < 9
        || length >= PLATFORM_MAX_PATH
        || StrContains(path, "cfg/", false) != 0
        || StrContains(path, "..") != -1
        || StrContains(path, "\\") != -1
        || !StrEqual(path[length - 4], ".txt", false))
    {
        return false;
    }

    for (int i = 0; i < length; i++)
    {
        int character = path[i];
        bool isLetter = (character >= 'a' && character <= 'z')
            || (character >= 'A' && character <= 'Z');
        bool isDigit = character >= '0' && character <= '9';

        if (!isLetter && !isDigit
            && character != '_'
            && character != '-'
            && character != '.'
            && character != '/')
        {
            return false;
        }
    }

    return FileExists(path, true);
}

bool IsSafeMapName(const char[] mapName)
{
    int length = strlen(mapName);
    if (length <= 0 || length > 64)
        return false;

    for (int i = 0; i < length; i++)
    {
        int character = mapName[i];
        bool isLetter = (character >= 'a' && character <= 'z')
            || (character >= 'A' && character <= 'Z');
        bool isDigit = character >= '0' && character <= '9';

        if (!isLetter && !isDigit && character != '_' && character != '-')
            return false;
    }

    return true;
}

bool GetOwnerConfigName(const char[] value, char[] name, int nameSize)
{
    // Accept the "exec name.cfg" spelling, but only as a plain identifier so
    // the name cannot select a path or a different file after truncation.
    int length = strlen(value);
    if (length > 4 && StrEqual(value[length - 4], ".cfg", false))
        length -= 4;

    if (length <= 0 || length >= nameSize)
        return false;

    for (int i = 0; i < length; i++)
    {
        int character = value[i];
        bool isLetter = (character >= 'a' && character <= 'z')
            || (character >= 'A' && character <= 'Z');
        bool isDigit = character >= '0' && character <= '9';

        if (!isLetter && !isDigit && character != '_')
            return false;
    }

    strcopy(name, length + 1, value);
    return true;
}

bool IsAllowedTVDelay(const char[] value)
{
    // Whole seconds only. The engine reads any other text as 0, so a typo
    // would otherwise remove the delay.
    int length = strlen(value);
    if (length <= 0 || length > 3)
        return false;

    for (int i = 0; i < length; i++)
    {
        if (value[i] < '0' || value[i] > '9')
            return false;
    }

    return StringToInt(value) <= MAX_OWNER_TV_DELAY;
}

// Copies the text after the command name, without the one pair of quotes the
// engine strips from a ConVar value. commandLine is the trimmed raw line.
void GetOwnerCommandRawValue(const char[] commandLine, char[] value, int valueSize)
{
    int index = 0;
    while (commandLine[index] != '\0' && commandLine[index] != ' ')
        index++;
    while (commandLine[index] == ' ')
        index++;

    strcopy(value, valueSize, commandLine[index]);
    TrimString(value);

    int length = strlen(value);
    if (length >= 2 && value[0] == '"' && value[length - 1] == '"')
    {
        value[length - 1] = '\0';
        strcopy(value, valueSize, value[1]);
        TrimString(value);
    }
}

bool IsDecimalNumber(const char[] value, int maxDigits)
{
    int length = strlen(value);
    if (length <= 0 || length > maxDigits)
        return false;

    for (int i = 0; i < length; i++)
    {
        if (value[i] < '0' || value[i] > '9')
            return false;
    }

    return true;
}

// Parses a dotted IPv4 address "a.b.c.d" strictly.
bool ParseIPv4(const char[] value, int octets[4])
{
    char parts[4][8];
    if (CharCount(value, '.') != 3
        || ExplodeString(value, ".", parts, sizeof(parts), sizeof(parts[])) != 4)
    {
        return false;
    }

    for (int i = 0; i < 4; i++)
    {
        if (!IsDecimalNumber(parts[i], 3))
            return false;
        octets[i] = StringToInt(parts[i]);
        if (octets[i] > 255)
            return false;
    }
    return true;
}

bool ParseLogPort(const char[] value, int &port)
{
    if (!IsDecimalNumber(value, 5))
        return false;
    port = StringToInt(value);
    return port >= 1 && port <= 65535;
}

// Parses "a.b.c.d:port" strictly and writes it back in canonical form. Host
// names are not addresses here; see ParseLogHostAddress.
bool ParseLogAddress(const char[] value, char[] canonical, int canonicalSize, int octets[4])
{
    char halves[2][32];
    int port;
    if (CharCount(value, ':') != 1
        || ExplodeString(value, ":", halves, sizeof(halves), sizeof(halves[])) != 2
        || !ParseIPv4(halves[0], octets)
        || !ParseLogPort(halves[1], port))
    {
        return false;
    }

    Format(
        canonical, canonicalSize, "%d.%d.%d.%d:%d",
        octets[0], octets[1], octets[2], octets[3], port
    );
    return true;
}

// Parses "host.name:port" and writes the name in lowercase. A name is labels
// of letters, digits, and inner hyphens, joined by dots, as DNS host names
// are. Its last label must contain a letter, so that a mistyped IPv4 address
// such as 203.0.113.256 is refused rather than looked up. One label alone,
// such as localhost, parses, for IsSpecialUseLogHost to refuse.
bool ParseLogHostAddress(const char[] value, char[] host, int hostSize, int &port)
{
    int colon = FindCharInString(value, ':');
    if (colon <= 0
        || colon > MAX_LOG_HOST_LENGTH
        || colon >= hostSize
        || CharCount(value, ':') != 1
        || !ParseLogPort(value[colon + 1], port))
    {
        return false;
    }

    int labelLength = 0;
    bool labelHasLetter = false;
    for (int i = 0; i < colon; i++)
    {
        int character = value[i];
        if (character == '.')
        {
            if (labelLength == 0 || value[i - 1] == '-')
                return false;
            labelLength = 0;
            labelHasLetter = false;
            continue;
        }

        bool isLetter = (character >= 'a' && character <= 'z')
            || (character >= 'A' && character <= 'Z');
        bool isDigit = character >= '0' && character <= '9';
        if (!isLetter && !isDigit && character != '-')
            return false;
        if (character == '-' && labelLength == 0)
            return false;
        if (++labelLength > MAX_LOG_HOST_LABEL_LENGTH)
            return false;
        if (isLetter)
            labelHasLetter = true;
    }

    if (labelLength == 0 || value[colon - 1] == '-' || !labelHasLetter)
        return false;

    strcopy(host, colon + 1, value);
    for (int i = 0; host[i] != '\0'; i++)
        host[i] = CharToLower(host[i]);
    return true;
}

// Names that are never public: the special-use names DNS reserves (RFC 6761
// and later), and private-use .internal. A public resolver should not answer
// for them, but refusing them here gives a clear reason.
bool IsSpecialUseLogHost(const char[] host)
{
    int lastDot = FindCharInString(host, '.', true);
    int start = lastDot == -1 ? 0 : lastDot + 1;
    for (int i = 0; i < sizeof(g_sSpecialUseLogHosts); i++)
    {
        if (StrEqual(host[start], g_sSpecialUseLogHosts[i]))
            return true;
    }
    return false;
}

int CharCount(const char[] value, int character)
{
    int count = 0;
    for (int i = 0; value[i] != '\0'; i++)
    {
        if (value[i] == character)
            count++;
    }
    return count;
}

// Logs may only be sent to addresses on the public internet, never to the
// host, its private networks, or multicast and reserved ranges.
bool IsPublicIPv4(const int octets[4])
{
    int a = octets[0];
    int b = octets[1];

    if (a == 0 || a == 10 || a == 127 || a >= 224)
        return false;
    if (a == 100 && b >= 64 && b <= 127)
        return false;
    if (a == 169 && b == 254)
        return false;
    if (a == 172 && b >= 16 && b <= 31)
        return false;
    if (a == 192 && b == 168)
        return false;
    if (a == 192 && b == 0 && octets[2] == 0)
        return false;
    if (a == 198 && (b == 18 || b == 19))
        return false;

    return true;
}

bool IsPlainIdentifier(const char[] value, int maxLength)
{
    int length = strlen(value);
    if (length <= 0 || length > maxLength)
        return false;

    for (int i = 0; i < length; i++)
    {
        int character = value[i];
        bool isLetter = (character >= 'a' && character <= 'z')
            || (character >= 'A' && character <= 'Z');
        bool isDigit = character >= '0' && character <= '9';

        if (!isLetter && !isDigit && character != '_')
            return false;
    }

    return true;
}

// Argument rules for owner commands, whichever way they arrive. A command
// with no rule here accepts every native argument form. On refusal, message
// says what the command accepts. commandLine is the trimmed raw line.
bool AreOwnerCommandArgumentsAllowed(
    const char[] operation,
    int valueArgumentCount,
    const char[] firstValue,
    const char[] commandLine,
    char[] message,
    int messageSize
)
{
    if (StrEqual(operation, "changelevel"))
    {
        if (valueArgumentCount != 1 || !IsSafeMapName(firstValue))
        {
            strcopy(message, messageSize, "Changelevel requires exactly one map name containing only letters, numbers, underscores, or hyphens.");
            return false;
        }
        return !GetMapChangeRefusal(firstValue, message, messageSize);
    }

    // Reading the current delay takes no value argument.
    if (StrEqual(operation, OWNER_TV_DELAY_COMMAND))
    {
        if (valueArgumentCount == 0
            || (valueArgumentCount == 1 && IsAllowedTVDelay(firstValue)))
            return true;
        strcopy(message, messageSize, "tv_delay takes one whole number of seconds from 0 to 120.");
        return false;
    }

    // Reading the current size takes no value argument.
    if (StrEqual(operation, OWNER_DEFENDERS_COMMAND))
    {
        if (valueArgumentCount == 0)
            return true;
        int size = IsDecimalNumber(firstValue, 2) ? StringToInt(firstValue) : 0;
        if (valueArgumentCount == 1 && size >= 1 && size <= MAX_OWNER_DEFENDERS)
            return true;
        Format(message, messageSize, "%s takes one whole number from 1 to %d.", operation, MAX_OWNER_DEFENDERS);
        return false;
    }

    if (StrEqual(operation, OWNER_CONFIG_COMMAND))
    {
        char configName[64];
        if (valueArgumentCount == 1
            && GetOwnerConfigName(firstValue, configName, sizeof(configName))
            && IsAllowedConfig(configName))
            return true;
        strcopy(message, messageSize, "Unknown config. Use !config to see available options.");
        return false;
    }

    // Reading the current value takes no value argument. Setting it takes one
    // path argument; accepting more would make the native parsing ambiguous.
    if (StrEqual(operation, "mp_tournament_whitelist"))
    {
        if (valueArgumentCount == 0
            || (valueArgumentCount == 1 && IsSafeTournamentWhitelistPath(firstValue)))
            return true;
        strcopy(message, messageSize, "That command's arguments are not allowed. Tournament whitelists must be existing cfg/*.txt files.");
        return false;
    }

    // maps lists map names and changes nothing. The engine reads only its
    // first argument, so a second one is refused rather than ignored.
    if (StrEqual(operation, OWNER_MAPS_COMMAND))
    {
        if (valueArgumentCount <= 1)
            return true;
        strcopy(message, messageSize, "maps takes one part of a map name, or * for every map.");
        return false;
    }

    // These take no arguments: most report state, and logaddress_delall
    // removes every log receiver. hostname, maxplayers, tv_port, and
    // tv_status can be read but not changed.
    if (StrEqual(operation, "status")
        || StrEqual(operation, "users")
        || StrEqual(operation, "hostname")
        || StrEqual(operation, "maxplayers")
        || StrEqual(operation, "logaddress_list")
        || StrEqual(operation, "logaddress_delall")
        || StrEqual(operation, "tv_port")
        || StrEqual(operation, "tv_status"))
    {
        if (valueArgumentCount == 0)
            return true;
        Format(message, messageSize, "%s takes no arguments here.", operation);
        return false;
    }

    if (StrEqual(operation, "kickid"))
    {
        // By the user ID that status lists, or by SteamID. SourceTV must stay:
        // it records the demo and carries the broadcast. It has no SteamID,
        // so only its user ID needs checking.
        if (valueArgumentCount >= 1)
        {
            if (IsDecimalNumber(firstValue, 5))
            {
                int target = GetClientOfUserId(StringToInt(firstValue));
                if (target == 0 || (!IsClientSourceTV(target) && !IsClientReplay(target)))
                    return true;
            }
            else
            {
                char rawValue[MAX_OWNER_COMMAND_LINE];
                GetOwnerCommandRawValue(commandLine, rawValue, sizeof(rawValue));
                if (StrContains(rawValue, "STEAM_", false) == 0 || StrContains(rawValue, "[U:", false) == 0)
                    return true;
            }
        }
        strcopy(message, messageSize, "kickid takes a user ID from status or a SteamID, then an optional message. SourceTV cannot be kicked.");
        return false;
    }

    if (StrEqual(operation, "say"))
    {
        if (valueArgumentCount >= 1)
            return true;
        strcopy(message, messageSize, "say needs a message.");
        return false;
    }

    bool isJoinPassword = StrEqual(operation, "sv_password");
    if (isJoinPassword || StrEqual(operation, "tv_password"))
    {
        if (valueArgumentCount == 0)
            return true;

        // An empty password would open the server, or SourceTV, to everyone.
        char password[MAX_OWNER_COMMAND_LINE];
        GetOwnerCommandRawValue(commandLine, password, sizeof(password));
        int length = strlen(password);
        if (length > 0 && length <= MAX_OWNER_PASSWORD_LENGTH && StrContains(password, "\"") == -1)
            return true;
        Format(
            message, messageSize,
            "%s must be set to 1-%d characters without quotes; %s cannot be left open.",
            operation,
            MAX_OWNER_PASSWORD_LENGTH,
            isJoinPassword ? "the server" : "SourceTV"
        );
        return false;
    }

    if (StrEqual(operation, "log"))
    {
        // Logging feeds logs.tf and the log receivers, so it only goes on.
        if (valueArgumentCount == 0 || (valueArgumentCount == 1 && StrEqual(firstValue, "on", false)))
            return true;
        strcopy(message, messageSize, "Only \"log on\" is allowed.");
        return false;
    }

    if (StrEqual(operation, OWNER_WHITELIST_COMMAND))
    {
        if (valueArgumentCount == 0 || (valueArgumentCount == 1 && IsPlainIdentifier(firstValue, 64)))
            return true;
        strcopy(message, messageSize, "sm_whitelist_id takes one whitelist.tf ID of letters, numbers, and underscores.");
        return false;
    }

    bool isLogAdd = StrEqual(operation, "logaddress_add");
    if (isLogAdd || StrEqual(operation, "logaddress_del"))
    {
        // Log packets come from the server's own address, so a receiver would
        // learn the address that Steam's relays keep hidden.
        if (isLogAdd && !g_cvDirectConnect.BoolValue)
        {
            strcopy(message, messageSize, "Log receivers need a reservation with direct connections enabled.");
            return false;
        }

        char rawAddress[MAX_OWNER_COMMAND_LINE];
        char address[32];
        int octets[4];
        char host[MAX_LOG_HOST_LENGTH + 1];
        int port;
        GetOwnerCommandRawValue(commandLine, rawAddress, sizeof(rawAddress));
        bool isHost = false;
        if (!ParseLogAddress(rawAddress, address, sizeof(address), octets))
        {
            if (ParseLogHostAddress(rawAddress, host, sizeof(host), port))
            {
                if (isLogAdd && IsSpecialUseLogHost(host))
                {
                    strcopy(message, messageSize, "That host name is for local or special use. Logs can only be sent to a public IPv4 address.");
                    return false;
                }
                isHost = FindCharInString(host, '.') != -1;
            }

            if (!isHost)
            {
                Format(
                    message, messageSize,
                    "%s takes one IPv4 address or host name and a port from 1 to 65535, such as 203.0.113.5:27100 or logs.example.com:27100.",
                    operation
                );
                return false;
            }
        }

        if (!isLogAdd)
            return true;

        if (isHost)
        {
            // The command reports a name that is already added or resolving.
            if (FindOwnerLogHost(host, port, address, sizeof(address))
                || FindLogHostLookup(host, port) != -1)
                return true;

            if (g_iLogHostLookupsRunning >= MAX_LOG_HOST_LOOKUPS)
            {
                strcopy(message, messageSize, "Too many host names are being looked up. Try again in a few seconds.");
                return false;
            }
        }
        else if (!IsPublicIPv4(octets))
        {
            strcopy(message, messageSize, "Logs can only be sent to a public IPv4 address.");
            return false;
        }

        if ((isHost || !g_mOwnerLogAddresses.ContainsKey(address))
            && CountOwnerLogReceivers() >= MAX_OWNER_LOG_ADDRESSES)
        {
            Format(
                message, messageSize,
                "At most %d log receivers can be added. Remove one with logaddress_del first.",
                MAX_OWNER_LOG_ADDRESSES
            );
            return false;
        }
        return true;
    }

    return true;
}

// Keeps g_mOwnerLogAddresses in step with the engine's list once a log
// receiver command given as an IPv4 address, or logaddress_delall, has passed
// its checks and is about to run.
void TrackOwnerLogAddress(const char[] operation, const char[] commandLine)
{
    if (StrEqual(operation, "logaddress_delall"))
    {
        g_mOwnerLogAddresses.Clear();
        g_mOwnerLogHosts.Clear();
        // A lookup answered after this would add its receiver back.
        g_aLogHostLookups.Clear();
        return;
    }

    bool isLogAdd = StrEqual(operation, "logaddress_add");
    if (!isLogAdd && !StrEqual(operation, "logaddress_del"))
        return;

    char rawAddress[MAX_OWNER_COMMAND_LINE];
    char address[32];
    int octets[4];
    GetOwnerCommandRawValue(commandLine, rawAddress, sizeof(rawAddress));
    if (!ParseLogAddress(rawAddress, address, sizeof(address), octets))
        return;

    if (isLogAdd)
        g_mOwnerLogAddresses.SetValue(address, 1);
    else
        ForgetOwnerLogAddress(address);
}

// Receivers that are added, and host names still resolving, which will be.
int CountOwnerLogReceivers()
{
    return g_mOwnerLogAddresses.Size + g_aLogHostLookups.Length;
}

// The engine keeps one entry per address, so removing an address also
// removes every host name that was added as it.
void ForgetOwnerLogAddress(const char[] address)
{
    g_mOwnerLogAddresses.Remove(address);

    StringMapSnapshot hosts = g_mOwnerLogHosts.Snapshot();
    char key[MAX_LOG_HOST_LENGTH + 8];
    char hostAddress[32];
    for (int i = 0; i < hosts.Length; i++)
    {
        hosts.GetKey(i, key, sizeof(key));
        if (g_mOwnerLogHosts.GetString(key, hostAddress, sizeof(hostAddress))
            && StrEqual(hostAddress, address))
        {
            g_mOwnerLogHosts.Remove(key);
        }
    }
    delete hosts;
}

bool FindOwnerLogHost(const char[] host, int port, char[] address, int addressSize)
{
    char key[MAX_LOG_HOST_LENGTH + 8];
    Format(key, sizeof(key), "%s:%d", host, port);
    return g_mOwnerLogHosts.GetString(key, address, addressSize);
}

int FindLogHostLookup(const char[] host, int port)
{
    LogHostLookup lookup;
    for (int i = 0; i < g_aLogHostLookups.Length; i++)
    {
        g_aLogHostLookups.GetArray(i, lookup);
        if (lookup.port == port && StrEqual(lookup.host, host))
            return i;
    }
    return -1;
}

int FindLogHostLookupById(int id)
{
    LogHostLookup lookup;
    for (int i = 0; i < g_aLogHostLookups.Length; i++)
    {
        g_aLogHostLookups.GetArray(i, lookup);
        if (lookup.id == id)
            return i;
    }
    return -1;
}

// Returns true when commandLine is logaddress_add or logaddress_del with a
// host name, which RunOwnerLogHostCommand handles instead of the engine.
bool GetOwnerLogHostCommand(
    const char[] operation,
    const char[] commandLine,
    char[] host,
    int hostSize,
    int &port
)
{
    if (!StrEqual(operation, "logaddress_add") && !StrEqual(operation, "logaddress_del"))
        return false;

    char rawAddress[MAX_OWNER_COMMAND_LINE];
    char address[32];
    int octets[4];
    GetOwnerCommandRawValue(commandLine, rawAddress, sizeof(rawAddress));
    return !ParseLogAddress(rawAddress, address, sizeof(address), octets)
        && ParseLogHostAddress(rawAddress, host, hostSize, port);
}

// Runs logaddress_add or logaddress_del for a host name that has passed the
// argument checks. The engine never sees the name: an add starts a lookup
// and returns, and a delete removes the address the add gave the engine.
void RunOwnerLogHostCommand(
    int client,
    const char[] actorSteamID,
    bool viaRcon,
    const char[] operation,
    const char[] host,
    int port,
    char[] response,
    int responseSize,
    char[] outcome,
    int outcomeSize
)
{
    strcopy(outcome, outcomeSize, "ok");
    char address[32];
    int pending = FindLogHostLookup(host, port);

    if (StrEqual(operation, "logaddress_del"))
    {
        if (pending != -1)
        {
            g_aLogHostLookups.Erase(pending);
            Format(response, responseSize, "Stopped looking up %s; no log receiver was added.", host);
        }
        else if (FindOwnerLogHost(host, port, address, sizeof(address)))
        {
            ForgetOwnerLogAddress(address);
            char output[256];
            ServerCommandEx(output, sizeof(output), "logaddress_del %s", address);
            Format(response, responseSize, "Removed log receiver %s:%d (%s).", host, port, address);
        }
        else
        {
            Format(response, responseSize, "%s:%d is not a log receiver.", host, port);
        }
        return;
    }

    if (FindOwnerLogHost(host, port, address, sizeof(address)))
    {
        Format(response, responseSize, "%s:%d is already a log receiver, as %s.", host, port, address);
        return;
    }
    if (pending != -1)
    {
        Format(response, responseSize, "%s is already being looked up.", host);
        return;
    }

    LogHostLookup lookup;
    lookup.id = ++g_iLastLogHostLookupId;
    lookup.resolver = 0;
    lookup.port = port;
    lookup.userId = client > 0 ? GetClientUserId(client) : 0;
    lookup.viaRcon = viaRcon;
    strcopy(lookup.host, sizeof(lookup.host), host);
    strcopy(lookup.actor, sizeof(lookup.actor), actorSteamID);
    g_aLogHostLookups.PushArray(lookup);
    RequestLogHostLookup(lookup);

    strcopy(outcome, outcomeSize, "resolving");
    Format(
        response, responseSize,
        "Looking up %s. It becomes a log receiver if it has a public IPv4 address; logaddress_list shows the receivers.",
        host
    );
}

void RequestLogHostLookup(const LogHostLookup lookup)
{
    HTTPRequest request = new HTTPRequest(g_sLogHostResolvers[lookup.resolver]);
    request.AppendQueryParam("name", "%s", lookup.host);
    request.AppendQueryParam("type", "A");
    request.SetHeader("Accept", "application/dns-json");
    request.ConnectTimeout = LOG_HOST_LOOKUP_TIMEOUT;
    request.Timeout = LOG_HOST_LOOKUP_TIMEOUT;
    request.Get(OnLogHostLookupResponse, lookup.id);
    g_iLogHostLookupsRunning++;
}

enum LogHostAnswer
{
    LogHostAnswer_Found,
    LogHostAnswer_NotPublic,
    LogHostAnswer_NoAddress,
    LogHostAnswer_NotFound,
    LogHostAnswer_Failed
}

public void OnLogHostLookupResponse(HTTPResponse response, any data, const char[] error)
{
    g_iLogHostLookupsRunning--;

    int index = FindLogHostLookupById(data);
    if (index == -1)
        return;

    // Taken off the list first, so that a response the code below cannot read
    // does not hold a receiver's place.
    LogHostLookup lookup;
    g_aLogHostLookups.GetArray(index, lookup);
    g_aLogHostLookups.Erase(index);

    int octets[4];
    LogHostAnswer answer = ReadLogHostAnswer(response, error, lookup.host, octets);
    if (answer == LogHostAnswer_Failed && lookup.resolver + 1 < sizeof(g_sLogHostResolvers))
    {
        lookup.resolver++;
        g_aLogHostLookups.PushArray(lookup);
        RequestLogHostLookup(lookup);
        return;
    }

    FinishLogHostLookup(lookup, answer, octets);
}

void CopyIPv4(const int source[4], int destination[4])
{
    for (int i = 0; i < 4; i++)
        destination[i] = source[i];
}

// Reads a DNS-over-HTTPS JSON answer. Found and NotPublic set octets to the
// address used, which is the first; any address that is not public makes the
// name NotPublic.
LogHostAnswer ReadLogHostAnswer(
    HTTPResponse response,
    const char[] error,
    const char[] host,
    int octets[4]
)
{
    if (error[0] != '\0')
    {
        LogError("[summon] Could not look up log receiver %s: %s", host, error);
        return LogHostAnswer_Failed;
    }
    if (response.Status != HTTPStatus_OK)
    {
        LogError("[summon] Resolver returned HTTP %d for log receiver %s", response.Status, host);
        return LogHostAnswer_Failed;
    }

    // The response frees its JSON; values taken from it must be freed here.
    JSONObject reply = view_as<JSONObject>(response.Data);
    if (reply == null || !reply.HasKey("Status"))
        return LogHostAnswer_Failed;

    // NXDOMAIN. Any other error, such as SERVFAIL, may pass.
    int status = reply.GetInt("Status");
    if (status == 3)
        return LogHostAnswer_NotFound;
    if (status != 0)
        return LogHostAnswer_Failed;
    if (!reply.HasKey("Answer"))
        return LogHostAnswer_NoAddress;

    // The answer lists the CNAME records the resolver followed, then the A
    // records of the name they lead to.
    JSONArray records = view_as<JSONArray>(reply.Get("Answer"));
    LogHostAnswer answer = LogHostAnswer_NoAddress;
    char data[64];
    int recordOctets[4];
    for (int i = 0; i < records.Length; i++)
    {
        JSONObject record = view_as<JSONObject>(records.Get(i));
        bool isAddress = record.HasKey("type") && record.GetInt("type") == 1;
        bool readable = isAddress
            && record.GetString("data", data, sizeof(data))
            && ParseIPv4(data, recordOctets);
        delete record;

        if (!isAddress)
            continue;
        if (!readable)
        {
            answer = LogHostAnswer_Failed;
            break;
        }

        if (answer == LogHostAnswer_NoAddress)
        {
            CopyIPv4(recordOctets, octets);
            answer = LogHostAnswer_Found;
        }
        if (!IsPublicIPv4(recordOctets))
        {
            CopyIPv4(recordOctets, octets);
            answer = LogHostAnswer_NotPublic;
            break;
        }
    }
    delete records;
    return answer;
}

// Adds the receiver a lookup found, or says why not. The command was answered
// when the lookup started, so the result goes to the owner command log, and
// to the owner's chat when they asked in game.
void FinishLogHostLookup(const LogHostLookup lookup, LogHostAnswer answer, const int octets[4])
{
    char address[32];
    Format(
        address, sizeof(address), "%d.%d.%d.%d:%d",
        octets[0], octets[1], octets[2], octets[3], lookup.port
    );

    char message[256];
    char outcome[64];
    bool added = false;
    if (!ReservationAllowsOwnerServerCommands())
    {
        strcopy(outcome, sizeof(outcome), "reservation_inactive");
        strcopy(message, sizeof(message), "The reservation is not active.");
    }
    else if (!g_cvDirectConnect.BoolValue)
    {
        strcopy(outcome, sizeof(outcome), "invalid_arguments");
        strcopy(message, sizeof(message), "Log receivers need a reservation with direct connections enabled.");
    }
    else if (answer == LogHostAnswer_Found)
    {
        if (!g_mOwnerLogAddresses.ContainsKey(address)
            && CountOwnerLogReceivers() >= MAX_OWNER_LOG_ADDRESSES)
        {
            strcopy(outcome, sizeof(outcome), "invalid_arguments");
            Format(
                message, sizeof(message),
                "%s was not added: at most %d log receivers can be added.",
                lookup.host, MAX_OWNER_LOG_ADDRESSES
            );
        }
        else
        {
            char output[256];
            ServerCommandEx(output, sizeof(output), "logaddress_add %s", address);
            g_mOwnerLogAddresses.SetValue(address, 1);
            char key[MAX_LOG_HOST_LENGTH + 8];
            Format(key, sizeof(key), "%s:%d", lookup.host, lookup.port);
            g_mOwnerLogHosts.SetString(key, address);
            added = true;
            Format(outcome, sizeof(outcome), "ok address=%s", address);
            Format(message, sizeof(message), "Added log receiver %s as %s.", key, address);
        }
    }
    else if (answer == LogHostAnswer_NotPublic)
    {
        Format(outcome, sizeof(outcome), "invalid_arguments address=%s", address);
        Format(
            message, sizeof(message),
            "%s has the address %d.%d.%d.%d. Logs can only be sent to a public IPv4 address.",
            lookup.host, octets[0], octets[1], octets[2], octets[3]
        );
    }
    else if (answer == LogHostAnswer_NoAddress)
    {
        strcopy(outcome, sizeof(outcome), "no_ipv4_address");
        Format(message, sizeof(message), "%s has no IPv4 address.", lookup.host);
    }
    else if (answer == LogHostAnswer_NotFound)
    {
        strcopy(outcome, sizeof(outcome), "host_not_found");
        Format(message, sizeof(message), "%s does not exist.", lookup.host);
    }
    else
    {
        strcopy(outcome, sizeof(outcome), "lookup_failed");
        Format(
            message, sizeof(message),
            "%s could not be looked up. Try again, or give its IPv4 address.",
            lookup.host
        );
    }

    char commandLine[MAX_LOG_HOST_LENGTH + 32];
    Format(commandLine, sizeof(commandLine), "logaddress_add %s:%d", lookup.host, lookup.port);
    LogOwnerCommand(lookup.actor, commandLine, lookup.viaRcon, outcome);

    int client = GetClientOfUserId(lookup.userId);
    if (client > 0 && IsClientInGame(client))
    {
        PrintToChat(
            client, "\x01[\x07FF6600Summon\x01] %s%s",
            added ? "" : "\x07FF6666", message
        );
    }
}

bool TryConsumeOwnerCommandCooldown()
{
    float now = GetEngineTime();
    float lastCommand = g_fLastOwnerCommand;

    if (lastCommand > 0.0 && now - lastCommand < OWNER_COMMAND_COOLDOWN)
        return false;

    g_fLastOwnerCommand = now;
    return true;
}

void LogOwnerCommand(
    const char[] actorSteamID,
    const char[] commandLine,
    bool viaRcon,
    const char[] outcome
)
{
    char safeCommand[MAX_OWNER_COMMAND_LINE];
    strcopy(safeCommand, sizeof(safeCommand), commandLine);

    for (int i = 0; safeCommand[i] != '\0'; i++)
    {
        int character = safeCommand[i];
        if ((character > 0 && character < 32) || character == 127)
            safeCommand[i] = ' ';
        else if (character == '"')
            safeCommand[i] = '\'';
    }

    // Keep passwords out of the log, including ones the checks refuse.
    for (int i = 0; i < sizeof(g_sOwnerSecretCommands); i++)
    {
        int length = strlen(g_sOwnerSecretCommands[i]);
        if (strncmp(safeCommand, g_sOwnerSecretCommands[i], length, false) == 0
            && safeCommand[length] == ' ')
        {
            Format(safeCommand, sizeof(safeCommand), "%s <hidden>", g_sOwnerSecretCommands[i]);
            break;
        }
    }

    LogMessage(
        "[summon] Owner command reservation=%d actor=%s command=\"%s\" outcome=%s%s",
        g_cvReservationNumber.IntValue,
        actorSteamID,
        safeCommand,
        outcome,
        viaRcon ? " via=rcon" : ""
    );
}

// ============================================================================
// Player Address Privacy
// ============================================================================

bool IsAsciiDigit(int character)
{
    return character >= '0' && character <= '9';
}

// Returns the length of the dotted IPv4 address that starts at text[start],
// or 0 when there is none. previous is the character before it. Longer dotted
// numbers, such as version strings, are not addresses.
int IPv4AddressLength(const char[] text, int start, int previous)
{
    if (IsAsciiDigit(previous) || previous == '.')
        return 0;

    int index = start;
    for (int part = 0; part < 4; part++)
    {
        int digits = 0;
        while (IsAsciiDigit(text[index]) && digits <= 3)
        {
            index++;
            digits++;
        }
        if (digits == 0 || digits > 3)
            return 0;
        if (part < 3)
        {
            if (text[index] != '.')
                return 0;
            index++;
        }
    }

    if (text[index] == '.' && IsAsciiDigit(text[index + 1]))
        return 0;
    return index - start;
}

// Replaces every IPv4 address in text with MASKED_IPV4 and keeps any port.
// Returns how many addresses were replaced. It works in place: status output
// can be 4 KB, and a second buffer that size does not fit on the plugin's
// heap beside the command's other buffers.
int MaskIPv4Addresses(char[] text)
{
    char masked[] = MASKED_IPV4;
    int written = 0;
    int count = 0;
    // The original character before text[index]; text[index - 1] may have
    // been overwritten already.
    int previous = '\0';

    for (int index = 0; text[index] != '\0'; )
    {
        int length = IsAsciiDigit(text[index]) ? IPv4AddressLength(text, index, previous) : 0;
        if (length > 0)
        {
            // MASKED_IPV4 is never longer than an address, so writing it
            // only replaces characters that have been read.
            for (int i = 0; masked[i] != '\0'; i++)
                text[written++] = masked[i];
            index += length;
            // An address ends with a digit.
            previous = '0';
            count++;
            continue;
        }
        previous = text[index];
        text[written++] = text[index++];
    }

    text[written] = '\0';
    return count;
}

// Appends one line to the private player address log, in the game log's
// format. LogToFileEx would also echo the line to the server console.
void WritePlayerAddressLog(const char[] line)
{
    File file = OpenFile(g_sPlayerAddressLogPath, "a");
    if (file == null)
    {
        LogError("[summon] Could not open %s", g_sPlayerAddressLogPath);
        return;
    }

    char time[32];
    FormatTime(time, sizeof(time), "%m/%d/%Y - %H:%M:%S");
    file.WriteLine("L %s: %s", time, line);
    delete file;
}

// The game logs each player's address once, when they connect:
//   "Name<2><[U:1:123]><>" connected, address "203.0.113.9:27005"
// The game log goes to the log file and to every log receiver, and owners
// can add receivers. So Summon writes the line as the game sent it to a
// SourceMod log that only the operator's archive collects, and logs a copy
// with the address masked in its place. SourceMod hands that copy straight to
// the engine, so it does not pass through this hook again. Bots and SourceTV
// log "none" as their address and are left alone.
public Action GameLog_MaskPlayerAddresses(const char[] message)
{
    // Most lines are not connect lines, so they leave here.
    if (StrContains(message, "connected, address \"") == -1)
        return Plugin_Continue;

    // The game ends each line with a line break, and LogToGame adds one.
    char line[MAX_GAME_LOG_LINE];
    strcopy(line, sizeof(line), message);
    int length = strlen(line);
    while (length > 0 && (line[length - 1] == '\n' || line[length - 1] == '\r'))
        line[--length] = '\0';

    // The address is the last quoted value on the line. Reading it from the
    // end means a player name that contains the same words cannot move it.
    if (length < 2 || line[length - 1] != '"')
        return Plugin_Continue;
    int valueStart = length - 1;
    while (valueStart > 0 && line[valueStart - 1] != '"')
        valueStart--;
    int markerLength = strlen("connected, address \"");
    int markerStart = valueStart - markerLength;
    if (markerStart < 0
        || strncmp(line[markerStart], "connected, address \"", markerLength) != 0)
    {
        return Plugin_Continue;
    }

    char address[MAX_GAME_LOG_LINE];
    strcopy(address, length - valueStart, line[valueStart]);
    if (MaskIPv4Addresses(address) == 0)
        return Plugin_Continue;

    WritePlayerAddressLog(line);
    line[valueStart] = '\0';
    LogToGame("%s%s\"", line, address);
    return Plugin_Handled;
}

// ============================================================================
// Restricted Owner Server Commands
// ============================================================================

public Action Command_OwnerServerCommand(int client, int args)
{
    if (client == 0)
    {
        PrintToServer("[summon] sm_command and sm_cmd are available to the reservation owner in-game");
        return Plugin_Stop;
    }

    if (client < 1 || client > MaxClients || !IsClientInGame(client) || IsFakeClient(client))
        return Plugin_Stop;

    if (!IsOwner(client))
    {
        PrintToChat(client, "\x01[\x07FF6600Summon\x01] \x07FF6666Only the active reservation owner can run server commands.");
        return Plugin_Stop;
    }

    char invokedCommand[16];
    GetCmdArg(0, invokedCommand, sizeof(invokedCommand));
    if (StrEqual(invokedCommand, "sm_cmd", false))
    {
        HandleOwnerServerCommand(client, args, "cmd");
    }
    else
    {
        HandleOwnerServerCommand(client, args, "command");
    }
    return Plugin_Stop;
}

public Action Listener_OwnerRcon(int client, const char[] command, int args)
{
    // Server console and the agent's authenticated container-local RCON path
    // must retain the normal unrestricted behavior.
    if (client == 0)
        return Plugin_Continue;

    if (client < 1 || client > MaxClients || !IsClientInGame(client) || IsFakeClient(client))
        return Plugin_Stop;

    // Preserve stock sm_rcon for callers who already have its configured
    // SourceMod access. This branch intentionally comes before IsOwner so a
    // site admin who owns a reservation keeps their existing privileges.
    if (CheckCommandAccess(client, command, ADMFLAG_RCON, false))
        return Plugin_Continue;

    if (!IsOwner(client))
    {
        PrintToChat(client, "\x01[\x07FF6600Summon\x01] \x07FF6666Only the active reservation owner can run server commands.");
        return Plugin_Stop;
    }

    // Every owner outcome is handled here so the raw argument string can
    // never fall through to SourceMod's unrestricted sm_rcon callback.
    HandleOwnerServerCommand(client, args, "rcon");
    return Plugin_Stop;
}

public Action Listener_OwnerAdmin(int client, const char[] command, int args)
{
    if (client == 0)
        return Plugin_Continue;

    if (client < 1 || client > MaxClients || !IsClientInGame(client) || IsFakeClient(client))
        return Plugin_Stop;

    // SourceMod administrators keep the stock admin menu. Command overrides
    // are honored because override_only is false.
    if (CheckCommandAccess(client, command, ADMFLAG_GENERIC, false))
        return Plugin_Continue;

    if (!IsOwner(client))
    {
        PrintToChat(client, "\x01[\x07FF6600Summon\x01] \x07FF6666Only the active reservation owner can open the Summon menu.");
        return Plugin_Stop;
    }

    ShowOwnerAdminMenu(client);
    return Plugin_Stop;
}

public Action Listener_ReservationWho(int client, const char[] command, int args)
{
    if (client == 0)
        return Plugin_Continue;

    if (client < 1 || client > MaxClients || !IsClientInGame(client) || IsFakeClient(client))
        return Plugin_Stop;

    // Keep SourceMod's admin-identification command for callers who can use
    // it; everyone else gets Summon's public reservation information.
    if (CheckCommandAccess(client, command, ADMFLAG_GENERIC, false))
        return Plugin_Continue;

    Command_Reservation(client, args);
    return Plugin_Stop;
}

public Action Listener_OwnerMap(int client, const char[] command, int args)
{
    if (client == 0)
        return Plugin_Continue;

    if (client < 1 || client > MaxClients || !IsClientInGame(client) || IsFakeClient(client))
        return Plugin_Stop;

    // Preserve stock sm_map for administrators with map-change access. An
    // owner without that access is routed through Summon's permission gate
    // and map-downloader forward instead.
    if (CheckCommandAccess(client, command, ADMFLAG_CHANGEMAP, false))
        return Plugin_Continue;

    HandleOwnerMapCommand(client, args, "map");
    return Plugin_Stop;
}

// The Whitelist Downloader plugin puts the ID into a file path and a server
// command as it is, so no player may pass anything but a plain ID.
public Action Listener_WhitelistId(int client, const char[] command, int args)
{
    // Configs load their whitelist this way, and owner commands that passed
    // the checks arrive here again.
    if (client == 0)
        return Plugin_Continue;

    if (client < 1 || client > MaxClients || !IsClientInGame(client) || IsFakeClient(client))
        return Plugin_Stop;

    // The last argument must stay true. The command is registered without
    // admin flags, and CheckCommandAccess would otherwise use those instead
    // of ADMFLAG_RCON and let everyone through.
    bool isAdmin = CheckCommandAccess(client, OWNER_WHITELIST_COMMAND, ADMFLAG_RCON, true);
    if (!isAdmin && !IsOwner(client))
    {
        PrintToChat(client, "\x01[\x07FF6600Summon\x01] \x07FF6666Only the active reservation owner can load a whitelist.");
        return Plugin_Stop;
    }

    if (args < 1)
    {
        PrintToChat(client, "\x01[\x07FF6600Summon\x01] Usage: \x0799FF99!whitelist_id <whitelist.tf ID>");
        return Plugin_Stop;
    }

    char whitelistId[PLATFORM_MAX_PATH];
    GetCmdArg(1, whitelistId, sizeof(whitelistId));

    if (isAdmin)
    {
        char message[256];
        if (AreOwnerCommandArgumentsAllowed(
            OWNER_WHITELIST_COMMAND, args, whitelistId, whitelistId, message, sizeof(message)
        ))
            return Plugin_Continue;

        PrintToChat(client, "\x01[\x07FF6600Summon\x01] \x07FF6666%s", message);
        return Plugin_Stop;
    }

    char arguments[MAX_OWNER_COMMAND_LINE + 1];
    GetCmdArgString(arguments, sizeof(arguments));
    char operation[MAX_OWNER_COMMAND_NAME] = OWNER_WHITELIST_COMMAND;
    char commandLine[MAX_OWNER_COMMAND_LINE + 1];
    int commandLength = Format(commandLine, sizeof(commandLine), "%s %s", operation, arguments);
    RunInGameOwnerCommand(
        client, operation, strlen(operation), commandLine, commandLength, args, whitelistId
    );
    return Plugin_Stop;
}

Action HandleOwnerServerCommand(int client, int args, const char[] trigger)
{
    if (args < 1)
    {
        PrintToChat(
            client,
            "\x01[\x07FF6600Summon\x01] Usage: \x0799FF99!%s <command> [arguments...]\x01. Available commands are configured by the server.",
            trigger
        );
        return Plugin_Handled;
    }

    char operation[256];
    int operationLength = GetCmdArg(1, operation, sizeof(operation));
    char commandLine[MAX_OWNER_COMMAND_LINE + 1];
    int commandLength = GetCmdArgString(commandLine, sizeof(commandLine));

    char firstValue[PLATFORM_MAX_PATH];
    if (args >= 2)
        GetCmdArg(2, firstValue, sizeof(firstValue));

    RunInGameOwnerCommand(
        client, operation, operationLength, commandLine, commandLength, args - 1, firstValue
    );
    return Plugin_Handled;
}

// Runs a command the owner typed in game, and shows them the result.
void RunInGameOwnerCommand(
    int client,
    char[] operation,
    int operationLength,
    const char[] commandLine,
    int commandLength,
    int valueArgumentCount,
    const char[] firstValue
)
{
    char actorSteamID[32];
    if (!GetClientAuthId(client, AuthId_SteamID64, actorSteamID, sizeof(actorSteamID)))
        strcopy(actorSteamID, sizeof(actorSteamID), "unknown");

    // Running the command can change the reply source, so keep the caller's.
    ReplySource replySource = GetCmdReplySource();
    char response[MAX_OWNER_COMMAND_RESPONSE];
    char errorCode[64];
    char errorMessage[256];
    bool succeeded = ExecuteOwnerServerCommand(
        client,
        actorSteamID,
        false,
        operation,
        operationLength,
        commandLine,
        commandLength,
        valueArgumentCount,
        firstValue,
        response,
        sizeof(response),
        errorCode,
        sizeof(errorCode),
        errorMessage,
        sizeof(errorMessage)
    );

    if (!succeeded)
    {
        if (IsClientConnected(client))
            PrintToChat(client, "\x01[\x07FF6600Summon\x01] \x07FF6666%s", errorMessage);
        return;
    }

    // A loaded config is already announced to everyone, including the owner.
    if (!IsClientConnected(client) || StrEqual(operation, OWNER_CONFIG_COMMAND))
        return;

    if (IsOwnerMapListing(operation, valueArgumentCount))
    {
        ReplyOwnerMapList(client, firstValue);
        if (replySource == SM_REPLY_TO_CHAT && IsClientInGame(client))
            PrintToChat(client, "\x01[\x07FF6600Summon\x01] The output is in your console.");
        return;
    }

    if (response[0] != '\0')
    {
        ReplyOwnerCommandOutput(client, replySource, response);
    }
    else if (IsClientInGame(client))
    {
        PrintToChat(client, "\x01[\x07FF6600Summon\x01] Command \x0799FF99%s\x01 dispatched.", operation);
    }
}

// A chat message holds one short line, so longer output, such as the player
// list from status, goes to the owner's console line by line instead.
void ReplyOwnerCommandOutput(int client, ReplySource replySource, const char[] response)
{
    bool multiline = StrContains(response, "\n") != -1;
    if (!multiline
        && (replySource != SM_REPLY_TO_CHAT || strlen(response) <= MAX_CHAT_REPLY_LENGTH))
    {
        ReplySource previous = SetCmdReplySource(replySource);
        ReplyToCommand(client, "%s", response);
        SetCmdReplySource(previous);
        return;
    }

    char line[MAX_GAME_LOG_LINE];
    int start = 0;
    while (response[start] != '\0')
    {
        int end = start;
        while (response[end] != '\0' && response[end] != '\n')
            end++;
        int length = end - start;
        if (length >= sizeof(line))
            length = sizeof(line) - 1;
        strcopy(line, length + 1, response[start]);
        PrintToConsole(client, "%s", line);
        start = response[end] == '\n' ? end + 1 : end;
    }

    if (replySource == SM_REPLY_TO_CHAT && IsClientInGame(client))
        PrintToChat(client, "\x01[\x07FF6600Summon\x01] The output is in your console.");
}

bool OwnerCommandFailure(
    const char[] actorSteamID,
    const char[] commandLine,
    bool viaRcon,
    const char[] code,
    const char[] message,
    char[] errorCode,
    int errorCodeSize,
    char[] errorMessage,
    int errorMessageSize
)
{
    strcopy(errorCode, errorCodeSize, code);
    strcopy(errorMessage, errorMessageSize, message);
    LogOwnerCommand(actorSteamID, commandLine, viaRcon, code);
    return false;
}

// viaRcon marks a command the agent's RCON gateway forwarded. Every route
// shares one allowlist and one set of argument rules; RCON only skips the
// cooldown, which the gateway replaces with its own rate limit. client is the
// owner who typed the command in game, or 0 for the web console and RCON.
bool ExecuteOwnerServerCommand(
    int client,
    const char[] actorSteamID,
    bool viaRcon,
    char[] operation,
    int operationLength,
    const char[] commandLine,
    int commandLength,
    int valueArgumentCount,
    const char[] firstValue,
    char[] response,
    int responseSize,
    char[] errorCode,
    int errorCodeSize,
    char[] errorMessage,
    int errorMessageSize
)
{
    response[0] = '\0';
    errorCode[0] = '\0';
    errorMessage[0] = '\0';

    if (!ReservationAllowsOwnerServerCommands())
        return OwnerCommandFailure(
            actorSteamID, commandLine, viaRcon, "reservation_inactive",
            "The reservation is not active.",
            errorCode, errorCodeSize, errorMessage, errorMessageSize
        );

    if (operationLength <= 0
        || operationLength >= 255
        || !NormalizeOwnerCommandName(operation))
    {
        return OwnerCommandFailure(
            actorSteamID, commandLine, viaRcon, "invalid_command_name",
            "That server command name is invalid.",
            errorCode, errorCodeSize, errorMessage, errorMessageSize
        );
    }

    if (g_mOwnerCommandAllowlist == null || g_iOwnerCommandCount <= 0)
        return OwnerCommandFailure(
            actorSteamID, commandLine, viaRcon, "allowlist_unavailable",
            "The server command allowlist is unavailable.",
            errorCode, errorCodeSize, errorMessage, errorMessageSize
        );

    bool isConfigCommand = StrEqual(operation, OWNER_CONFIG_COMMAND);
    if (!isConfigCommand
        && !g_mOwnerCommandAllowlist.ContainsKey(operation))
        return OwnerCommandFailure(
            actorSteamID, commandLine, viaRcon, "command_not_allowed",
            "That server command is not allowed.",
            errorCode, errorCodeSize, errorMessage, errorMessageSize
        );

    if ((g_bCustomMvMActive || g_bCustomMvMGuardActive) && IsBlockedDuringCustomMvM(operation))
        return OwnerCommandFailure(
            actorSteamID, commandLine, viaRcon, "custom_mission_restricted",
            "Cheats and bot commands are disabled while a custom MvM mission is active.",
            errorCode, errorCodeSize, errorMessage, errorMessageSize
        );

    if (!CommandExists(operation)
        || (StrEqual(operation, OWNER_CHEATS_COMMAND) && !IsCheatsGuardAvailable()))
    {
        return OwnerCommandFailure(
            actorSteamID, commandLine, viaRcon, "command_unavailable",
            "That server command is unavailable.",
            errorCode, errorCodeSize, errorMessage, errorMessageSize
        );
    }

    if (commandLength <= 0
        || commandLength >= MAX_OWNER_COMMAND_LINE
        || !IsSafeOwnerCommandLine(commandLine))
    {
        return OwnerCommandFailure(
            actorSteamID, commandLine, viaRcon, "unsafe_command",
            "That command line is not safe to run.",
            errorCode, errorCodeSize, errorMessage, errorMessageSize
        );
    }

    char argumentError[256];
    if (!AreOwnerCommandArgumentsAllowed(
        operation, valueArgumentCount, firstValue, commandLine,
        argumentError, sizeof(argumentError)
    ))
    {
        return OwnerCommandFailure(
            actorSteamID, commandLine, viaRcon,
            isConfigCommand ? "unknown_config" : "invalid_arguments",
            argumentError,
            errorCode, errorCodeSize, errorMessage, errorMessageSize
        );
    }

    if (!viaRcon && !TryConsumeOwnerCommandCooldown())
        return OwnerCommandFailure(
            actorSteamID, commandLine, viaRcon, "cooldown",
            "Please wait before running another server command.",
            errorCode, errorCodeSize, errorMessage, errorMessageSize
        );

    if (isConfigCommand)
    {
        char configName[64];
        GetOwnerConfigName(firstValue, configName, sizeof(configName));
        ExecuteConfig(configName);
        PrintToChatAll("\x01[\x07FF6600Summon\x01] \x0799FF99Loaded config: \x07FFFF00%s", configName);
        Format(response, responseSize, "Loaded config: %s", configName);
        LogOwnerCommand(actorSteamID, commandLine, viaRcon, "ok");
        return true;
    }

    // The caller prints the list, because it can be longer than response.
    if (IsOwnerMapListing(operation, valueArgumentCount))
    {
        LogOwnerCommand(actorSteamID, commandLine, viaRcon, "ok");
        return true;
    }

    char logHost[MAX_LOG_HOST_LENGTH + 1];
    int logPort;
    if (GetOwnerLogHostCommand(operation, commandLine, logHost, sizeof(logHost), logPort))
    {
        char outcome[32];
        RunOwnerLogHostCommand(
            client, actorSteamID, viaRcon, operation, logHost, logPort,
            response, responseSize, outcome, sizeof(outcome)
        );
        LogOwnerCommand(actorSteamID, commandLine, viaRcon, outcome);
        return true;
    }

    TrackOwnerLogAddress(operation, commandLine);

    // Match stock sm_rcon's synchronous execution/output behavior. The fixed
    // format string prevents user input from becoming format directives.
    ServerCommandEx(response, responseSize, "%s", commandLine);
    TrimString(response);

    // status lists every player's address, and the server's own, which is
    // not shown to owners whose players connect through Steam's relays. Run
    // over RCON, a command prints its output after this returns, so the
    // agent's RCON gateway and the web console mask that output themselves.
    if (StrEqual(operation, "status"))
        MaskIPv4Addresses(response);

    // The engine prints nothing when sv_cheats is set. The output is other
    // plugins' log lines and StAC's error report, so state the result plainly.
    // Run from RCON, the command has not executed yet, so go by the requested
    // value, which the engine reads as a number.
    if (valueArgumentCount > 0 && StrEqual(operation, OWNER_CHEATS_COMMAND))
    {
        strcopy(
            response,
            responseSize,
            RoundToZero(StringToFloat(firstValue)) != 0
                ? "Cheats are on. Maps cannot run server commands until the map changes with cheats off."
                : "Cheats are off. Change the map to remove anything players set up while they were on."
        );
    }

    LogOwnerCommand(actorSteamID, commandLine, viaRcon, "ok");
    return true;
}

bool IsValidOwnerCommandActor(const char[] actorSteamID)
{
    if (strlen(actorSteamID) != 17)
        return false;
    for (int i = 0; actorSteamID[i] != '\0'; i++)
    {
        if (actorSteamID[i] < '0' || actorSteamID[i] > '9')
            return false;
    }
    return true;
}

bool ExtractServerOwnerCommandLine(char[] commandLine, int commandLineSize)
{
    char allArguments[MAX_OWNER_COMMAND_LINE + 64];
    int length = GetCmdArgString(allArguments, sizeof(allArguments));
    if (length <= 0 || length >= sizeof(allArguments) - 1)
        return false;

    int index = 0;
    while (allArguments[index] == ' ')
        index++;
    while (allArguments[index] != '\0' && allArguments[index] != ' ')
        index++;
    while (allArguments[index] == ' ')
        index++;

    int commandLength = strlen(allArguments[index]);
    if (commandLength <= 0 || commandLength >= commandLineSize)
        return false;
    strcopy(commandLine, commandLineSize, allArguments[index]);
    TrimString(commandLine);
    return commandLine[0] != '\0';
}

public Action Command_ServerOwnerCommand(int args)
{
    return RunServerOwnerCommand(args, false);
}

// Called by the agent's RCON gateway with one command a remote RCON client
// sent. The gateway forwards one command per call and never a semicolon or
// line break, which the engine would split before this callback ran.
public Action Command_ServerRconCommand(int args)
{
    // The gateway only forwards commands from callers that gave the owner's
    // RCON password.
    g_fLastRconCommand = GetEngineTime();
    return RunServerOwnerCommand(args, true);
}

Action RunServerOwnerCommand(int args, bool viaRcon)
{
    char actorSteamID[32];
    if (args >= 1)
        GetCmdArg(1, actorSteamID, sizeof(actorSteamID));

    char commandLine[MAX_OWNER_COMMAND_LINE];
    if (args < 2
        || !IsValidOwnerCommandActor(actorSteamID)
        || !ExtractServerOwnerCommandLine(commandLine, sizeof(commandLine)))
    {
        PrintToServer("%s ERROR invalid_request", OWNER_COMMAND_RESULT_MARKER);
        PrintToServer("The owner command request is invalid.");
        LogOwnerCommand(actorSteamID, "<invalid>", viaRcon, "invalid_request");
        return Plugin_Handled;
    }

    char operation[256];
    int operationLength = GetCmdArg(2, operation, sizeof(operation));
    char firstValue[PLATFORM_MAX_PATH];
    if (args >= 3)
        GetCmdArg(3, firstValue, sizeof(firstValue));

    char response[MAX_OWNER_COMMAND_RESPONSE];
    char errorCode[64];
    char errorMessage[256];
    bool succeeded = ExecuteOwnerServerCommand(
        0,
        actorSteamID,
        viaRcon,
        operation,
        operationLength,
        commandLine,
        strlen(commandLine),
        args - 2,
        firstValue,
        response,
        sizeof(response),
        errorCode,
        sizeof(errorCode),
        errorMessage,
        sizeof(errorMessage)
    );

    if (!succeeded)
    {
        PrintToServer("%s ERROR %s", OWNER_COMMAND_RESULT_MARKER, errorCode);
        PrintToServer("%s", errorMessage);
        return Plugin_Handled;
    }

    PrintToServer("%s OK", OWNER_COMMAND_RESULT_MARKER);
    if (IsOwnerMapListing(operation, args - 2))
        ReplyOwnerMapList(0, firstValue);
    else if (response[0] != '\0')
        PrintToServer("%s", response);
    return Plugin_Handled;
}

// ============================================================================
// Expiry Countdown
// ============================================================================

// Thresholds (in seconds remaining) at which to show warnings.
// Hours/minutes use yellow, final minute uses red, seconds use red.
public Action Timer_ExpiryCheck(Handle timer)
{
    int endsAt = g_cvEndsAt.IntValue;
    if (endsAt == 0)
        return Plugin_Continue;

    int remaining = endsAt - GetTime();

    // Show warnings at specific thresholds
    switch (remaining)
    {
        case 10800: PrintToChatAll("\x01[\x07FF6600Summon\x01] \x07FFFF00This reservation ends in 3 hours.");
        case 7200:  PrintToChatAll("\x01[\x07FF6600Summon\x01] \x07FFFF00This reservation ends in 2 hours.");
        case 3600:  PrintToChatAll("\x01[\x07FF6600Summon\x01] \x07FFFF00This reservation ends in 1 hour.");
        case 1800:  PrintToChatAll("\x01[\x07FF6600Summon\x01] \x07FFFF00This reservation ends in 30 minutes.");
        case 900:   PrintToChatAll("\x01[\x07FF6600Summon\x01] \x07FFFF00This reservation ends in 15 minutes.");
        case 300:   PrintToChatAll("\x01[\x07FF6600Summon\x01] \x07FFFF00This reservation ends in 5 minutes.");
        case 60:    PrintToChatAll("\x01[\x07FF6600Summon\x01] \x07FF6666This reservation ends in 1 minute!");
        case 30:    PrintToChatAll("\x01[\x07FF6600Summon\x01] \x07FF6666This reservation ends in 30 seconds!");
        case 20:    PrintToChatAll("\x01[\x07FF6600Summon\x01] \x07FF6666This reservation ends in 20 seconds!");
        case 10:    PrintToChatAll("\x01[\x07FF6600Summon\x01] \x07FF6666This reservation ends in 10 seconds!");
        case 5:     PrintToChatAll("\x01[\x07FF6600Summon\x01] \x07FF6666This reservation ends in 5 seconds!");
        case 4:     PrintToChatAll("\x01[\x07FF6600Summon\x01] \x07FF6666This reservation ends in 4 seconds!");
        case 3:     PrintToChatAll("\x01[\x07FF6600Summon\x01] \x07FF6666This reservation ends in 3 seconds!");
        case 2:     PrintToChatAll("\x01[\x07FF6600Summon\x01] \x07FF6666This reservation ends in 2 seconds!");
        case 1:     PrintToChatAll("\x01[\x07FF6600Summon\x01] \x07FF6666This reservation ends in 1 second!");
    }

    // Kick all players when time expires
    if (remaining <= 0 && !g_bExpiryKickDone)
    {
        g_bExpiryKickDone = true;
        PrintToChatAll("\x01[\x07FF6600Summon\x01] \x0799FF99Reservation has expired. Thanks for playing!");

        for (int i = 1; i <= MaxClients; i++)
        {
            if (IsClientInGame(i) && !IsFakeClient(i))
            {
                KickClient(i, "Reservation expired. Thanks for playing!");
            }
        }

        // Stop the timer
        g_hExpiryTimer = INVALID_HANDLE;
        return Plugin_Stop;
    }

    return Plugin_Continue;
}

// ============================================================================
// Chat Commands
// ============================================================================

public Action Command_Pause(int client, int args)
{
    return HandlePauseCommand(client, args, "pause", "setpause");
}

public Action Command_Unpause(int client, int args)
{
    return HandlePauseCommand(client, args, "unpause", "unpause");
}

Action HandlePauseCommand(int client, int args, const char[] trigger, const char[] command)
{
    if (client == 0)
    {
        ReplyToCommand(client, "[SM] Pause commands must be used by a player in game.");
        return Plugin_Handled;
    }
    if (client < 1 || client > MaxClients || !IsClientInGame(client) || IsFakeClient(client))
        return Plugin_Handled;

    if (args != 0)
    {
        ReplyToCommand(client, "[SM] Usage: !%s", trigger);
        return Plugin_Handled;
    }

    ConVar pausable = FindConVar("sv_pausable");
    if (pausable == null || !pausable.BoolValue)
    {
        ReplyToCommand(client, "[SM] Pausing is disabled by the current config.");
        return Plugin_Handled;
    }

    // Keep F2's player attribution, state restoration, and unpause countdown.
    // setpause is explicit, so repeated !pause requests cannot toggle an unpause.
    FakeClientCommandEx(client, "%s", command);
    return Plugin_Handled;
}

public Action Command_Reservation(int client, int args)
{
    char ownerName[64];
    char timeRemaining[64];

    g_cvOwnerName.GetString(ownerName, sizeof(ownerName));
    int reservationNumber = g_cvReservationNumber.IntValue;
    int remaining = GetTimeRemaining();

    FormatTimeRemaining(remaining, timeRemaining, sizeof(timeRemaining));

    PrintToChat(client, "\x01[\x07FF6600Summon\x01] \x0799FF99Reservation #%d", reservationNumber);
    PrintToChat(client, "\x01[\x07FF6600Summon\x01] Reserved by: \x0799FF99%s", ownerName);
    PrintToChat(client, "\x01[\x07FF6600Summon\x01] Time remaining: \x0799FF99%s", timeRemaining);

    return Plugin_Handled;
}

void ShowOwnerAdminMenu(int client)
{
    Menu menu = new Menu(OwnerAdminMenuHandler);

    char title[64];
    Format(title, sizeof(title), "Summon - Reservation #%d", g_cvReservationNumber.IntValue);
    menu.SetTitle(title);
    menu.AddItem("reservation", "Reservation Information");
    menu.AddItem("map", "Change Map");
    if (IsMannVsMachine() && GetMvMResource() != -1)
        menu.AddItem("mvm", "Mann vs. Machine");
    menu.AddItem("config", "Load Competitive Config");
    menu.AddItem("restart", "Restart Match");

    if (g_bEndCountdownActive)
        menu.AddItem("cancel", "Cancel Reservation End");
    else
        menu.AddItem("end", "End Reservation");

    menu.Display(client, 30);
}

public int OwnerAdminMenuHandler(Menu menu, MenuAction action, int param1, int param2)
{
    if (action == MenuAction_Select)
    {
        // Menu callbacks can run after the active reservation changes. Check
        // ownership again before exposing or executing an owner function.
        if (!IsOwner(param1))
        {
            PrintToChat(param1, "\x01[\x07FF6600Summon\x01] \x07FF6666Only the active reservation owner can use this menu.");
            return 0;
        }

        char info[32];
        menu.GetItem(param2, info, sizeof(info));

        if (StrEqual(info, "reservation"))
            Command_Reservation(param1, 0);
        else if (StrEqual(info, "map"))
            ShowOwnerMapMenu(param1);
        else if (StrEqual(info, "mvm"))
        {
            if (CanUseMvMCommand(param1))
                ShowMvMMenu(param1);
        }
        else if (StrEqual(info, "config"))
            ShowLeagueMenu(param1);
        else if (StrEqual(info, "restart"))
            ShowRestartMenu(param1);
        else if (StrEqual(info, "end"))
            Command_End(param1, 0);
        else if (StrEqual(info, "cancel"))
            Command_Cancel(param1, 0);
    }
    else if (action == MenuAction_End)
    {
        delete menu;
    }
    return 0;
}

public Action Command_End(int client, int args)
{
    if (!IsOwner(client))
    {
        PrintToChat(client, "\x01[\x07FF6600Summon\x01] \x07FF6666Only the reservation owner can end the reservation.");
        return Plugin_Handled;
    }

    if (g_bEndCountdownActive)
    {
        PrintToChat(client, "\x01[\x07FF6600Summon\x01] End countdown already in progress. Use \x0799FF99!cancel\x01 to abort.");
        return Plugin_Handled;
    }

    // Start the end countdown
    g_bEndCountdownActive = true;
    g_iEndCountdown = END_COUNTDOWN_SECONDS;

    PrintToChatAll("\x01[\x07FF6600Summon\x01] \x07FFFF00Reservation ending in %d seconds!", END_COUNTDOWN_SECONDS);
    PrintToChatAll("\x01[\x07FF6600Summon\x01] Type \x0799FF99!cancel\x01 to abort.");

    g_hEndTimer = CreateTimer(1.0, Timer_EndCountdown, _, TIMER_REPEAT);

    return Plugin_Handled;
}

public Action Timer_EndCountdown(Handle timer)
{
    g_iEndCountdown--;

    if (!g_bEndCountdownActive)
    {
        // Countdown was cancelled
        g_hEndTimer = INVALID_HANDLE;
        return Plugin_Stop;
    }

    if (g_iEndCountdown <= 0)
    {
        // Countdown finished - end the reservation
        g_bEndCountdownActive = false;
        g_hEndTimer = INVALID_HANDLE;

        ExecuteReservationEnd();
        return Plugin_Stop;
    }

    // Show countdown at 5, 4, 3, 2, 1
    if (g_iEndCountdown <= 5)
    {
        PrintToChatAll("\x01[\x07FF6600Summon\x01] \x07FFFF00Reservation ending in %d seconds...", g_iEndCountdown);
    }

    return Plugin_Continue;
}

void ExecuteReservationEnd()
{
    CleanupCustomMvMFiles();
    // Call backend to end reservation
    char backendURL[256];
    char apiKey[64];

    g_cvBackendURL.GetString(backendURL, sizeof(backendURL));
    g_cvAPIKey.GetString(apiKey, sizeof(apiKey));

    int reservationNumber = g_cvReservationNumber.IntValue;

    if (strlen(backendURL) > 0 && strlen(apiKey) > 0)
    {
        char url[512];
        Format(url, sizeof(url), "%s/internal/reservations/%d/end", backendURL, reservationNumber);

        HTTPRequest request = new HTTPRequest(url);
        request.SetHeader("X-API-Key", apiKey);
        request.SetHeader("Content-Type", "application/json");

        // Create empty JSON body for POST
        JSONObject body = new JSONObject();
        request.Post(body, OnEndResponse);
        delete body;
    }

    // Show final message
    PrintToChatAll("\x01[\x07FF6600Summon\x01] \x0799FF99Thanks for playing!");

    // Kick all players after 5 seconds
    CreateTimer(5.0, Timer_KickAll);
}

public void OnEndResponse(HTTPResponse response, any data, const char[] error)
{
    if (strlen(error) > 0)
    {
        LogError("[summon] Failed to notify backend of reservation end: %s", error);
        return;
    }

    if (response.Status != HTTPStatus_OK)
    {
        LogError("[summon] Backend returned HTTP %d for reservation end", response.Status);
    }
}

public Action Timer_KickAll(Handle timer)
{
    for (int i = 1; i <= MaxClients; i++)
    {
        if (IsClientInGame(i) && !IsFakeClient(i))
        {
            KickClient(i, "Reservation ended. Thanks for playing!");
        }
    }
    return Plugin_Stop;
}

public Action Command_Cancel(int client, int args)
{
    if (!IsOwner(client))
    {
        PrintToChat(client, "\x01[\x07FF6600Summon\x01] \x07FF6666Only the reservation owner can cancel.");
        return Plugin_Handled;
    }

    if (!g_bEndCountdownActive)
    {
        PrintToChat(client, "\x01[\x07FF6600Summon\x01] No end countdown active.");
        return Plugin_Handled;
    }

    g_bEndCountdownActive = false;

    if (g_hEndTimer != INVALID_HANDLE)
    {
        KillTimer(g_hEndTimer);
        g_hEndTimer = INVALID_HANDLE;
    }

    PrintToChatAll("\x01[\x07FF6600Summon\x01] \x0799FF99Reservation end cancelled.");

    return Plugin_Handled;
}

// ============================================================================
// Map Change (permission gate -- download logic is in mapdownloader plugin)
// ============================================================================

// Whether the current map plays Mann vs. Machine, which the game sets from the
// map's entities.
bool IsMannVsMachine()
{
    return FindEntityByClassname(-1, "tf_gamerules") != -1
        && GameRules_GetProp("m_bPlayingMannVsMachine") != 0;
}

// Before a map loads, only its name tells it is a Mann vs. Machine map. The
// game looks up a map's missions by its name, and these maps are named mvm_*.
bool IsMannVsMachineMapName(const char[] mapName)
{
    return strncmp(mapName, "mvm_", 4, false) == 0;
}

// Gets why the server cannot change to a map. Returns false if it can.
bool GetMapChangeRefusal(const char[] mapName, char[] message, int messageSize)
{
    if (MaxClients >= MVM_MIN_MAX_CLIENTS || !IsMannVsMachineMapName(mapName))
        return false;

    Format(
        message,
        messageSize,
        "Cannot change to %s: Mann vs. Machine maps need a server started with 32 player slots, and this one has fewer.",
        mapName
    );
    return true;
}

public Action Command_Map(int client, int args)
{
    if (client == 0)
    {
        // Server console: let the mapdownloader plugin handle it directly
        return Plugin_Continue;
    }

    return HandleOwnerMapCommand(client, args, "changemap");
}

Action HandleOwnerMapCommand(int client, int args, const char[] trigger)
{
    if (!IsOwner(client))
    {
        PrintToChat(client, "\x01[\x07FF6600Summon\x01] \x07FF6666Only the reservation owner can change the map.");
        return Plugin_Handled;
    }

    if (args < 1)
    {
        PrintToChat(client, "\x01[\x07FF6600Summon\x01] Usage: !%s <mapname>", trigger);
        return Plugin_Handled;
    }

    char mapName[PLATFORM_MAX_PATH];
    GetCmdArg(1, mapName, sizeof(mapName));

    // File names on the server and on FastDL are case-sensitive.
    ArrayList matches = CollectOwnerMapNames(mapName);
    int exact = FindMapNameInList(matches, mapName);
    if (exact != -1)
        matches.GetString(exact, mapName, sizeof(mapName));
    delete matches;

    // Part of a name is only looked up in MapDownloader_OnMapNotFound, once
    // FastDL turns out to have no map by exactly this name.
    RequestOwnerMapChange(client, mapName);
    return Plugin_Handled;
}

int FindMapNameInList(ArrayList names, const char[] mapName)
{
    char name[MAX_MAP_NAME_LENGTH];
    for (int i = 0; i < names.Length; i++)
    {
        names.GetString(i, name, sizeof(name));
        if (StrEqual(name, mapName, false))
            return i;
    }
    return -1;
}

public Action MapDownloader_OnMapNotFound(int client, const char[] mapName)
{
    // Only for !map and !changemap. Whatever else changes the map, such as a
    // lobby site over RCON, uses full names and could not answer a menu.
    if (!IsOwner(client))
        return Plugin_Continue;

    // A full name that FastDL lacks must not be requested again.
    ArrayList matches = CollectOwnerMapNames(mapName);
    if (matches.Length == 0 || FindMapNameInList(matches, mapName) != -1)
    {
        delete matches;
        return Plugin_Continue;
    }

    if (matches.Length == 1)
    {
        char match[MAX_MAP_NAME_LENGTH];
        matches.GetString(0, match, sizeof(match));
        LogMessage("[summon] Map name \"%s\" matches %s", mapName, match);
        RequestOwnerMapChange(client, match);
    }
    else
    {
        char title[MAX_MAP_NAME_LENGTH + 32];
        Format(title, sizeof(title), "Maps matching \"%s\"", mapName);
        PrintToChat(
            client,
            "\x01[\x07FF6600Summon\x01] %d maps match \x0799FF99%s\x01. Choose one from the menu.",
            matches.Length,
            mapName
        );
        DisplayOwnerMapMenu(client, matches, title, false);
    }

    delete matches;
    return Plugin_Handled;
}

void RequestOwnerMapChange(int client, const char[] mapName)
{
    // Refused before mapdownloader would download the map.
    char refusal[256];
    if (GetMapChangeRefusal(mapName, refusal, sizeof(refusal)))
    {
        PrintToChat(client, "\x01[\x07FF6600Summon\x01] \x07FF6666%s", refusal);
        return;
    }

    // Fire forward so mapdownloader (or other plugins) can act on it.
    Action result;
    Call_StartForward(g_fwdOnMapChangeRequested);
    Call_PushCell(client);
    Call_PushString(mapName);
    Call_Finish(result);
}

void ShowOwnerMapMenu(int client)
{
    ArrayList names = CollectOwnerMapNames("*");
    if (names.Length == 0)
    {
        delete names;
        PrintToChat(client, "\x01[\x07FF6600Summon\x01] \x07FF6666No maps to display. Use \x0799FF99!map <mapname>\x01 instead.");
        return;
    }

    DisplayOwnerMapMenu(client, names, "Change Map", true);
    delete names;
}

// The back button leads to the !admin menu.
void DisplayOwnerMapMenu(int client, ArrayList names, const char[] title, bool backButton)
{
    Menu menu = new Menu(OwnerMapMenuHandler);
    menu.SetTitle("%s", title);
    menu.ExitBackButton = backButton;

    char mapName[MAX_MAP_NAME_LENGTH];
    for (int i = 0; i < names.Length; i++)
    {
        names.GetString(i, mapName, sizeof(mapName));
        menu.AddItem(mapName, mapName);
    }

    menu.Display(client, 30);
}

public int OwnerMapMenuHandler(Menu menu, MenuAction action, int param1, int param2)
{
    if (action == MenuAction_Select)
    {
        if (!IsOwner(param1))
        {
            PrintToChat(param1, "\x01[\x07FF6600Summon\x01] \x07FF6666Only the active reservation owner can change the map.");
            return 0;
        }

        char mapName[PLATFORM_MAX_PATH];
        menu.GetItem(param2, mapName, sizeof(mapName));
        RequestOwnerMapChange(param1, mapName);
    }
    else if (action == MenuAction_Cancel && param2 == MenuCancel_ExitBack)
    {
        if (IsOwner(param1))
            ShowOwnerAdminMenu(param1);
    }
    else if (action == MenuAction_End)
    {
        delete menu;
    }
    return 0;
}

// ============================================================================
// Mann vs. Machine Commands (owner only)
// ============================================================================

// Checks that the caller may run a Mann vs. Machine command here, and tells
// them why not. The server console may, like the reservation owner.
bool CanUseMvMCommand(int client)
{
    if (client != 0 && !IsOwner(client))
    {
        ReplyMvM(client, true, "Only the reservation owner can use this command.");
        return false;
    }
    if (!IsMannVsMachine() || GetMvMResource() == -1)
    {
        ReplyMvM(client, true, "This command only works on Mann vs. Machine maps.");
        return false;
    }
    return true;
}

void ReplyMvM(int client, bool isError, const char[] format, any ...)
{
    char message[256];
    VFormat(message, sizeof(message), format, 4);

    if (client == 0)
        PrintToServer("[summon] %s", message);
    else if (IsClientInGame(client))
        PrintToChat(client, "\x01[\x07FF6600Summon\x01] %s%s", isError ? "\x07FF6666" : "", message);
}

// Tells every player what the owner did. The server console sees no chat.
void AnnounceMvM(int client, const char[] format, any ...)
{
    char message[256];
    VFormat(message, sizeof(message), format, 3);

    PrintToChatAll("\x01[\x07FF6600Summon\x01] \x0799FF99%s", message);
    if (client == 0)
        PrintToServer("[summon] %s", message);
}

int GetMvMResource()
{
    return FindEntityByClassname(-1, "tf_objective_resource");
}

int GetMvMWave()
{
    return GetEntProp(GetMvMResource(), Prop_Send, "m_nMannVsMachineWaveCount");
}

int GetMvMWaveTotal()
{
    return GetEntProp(GetMvMResource(), Prop_Send, "m_nMannVsMachineMaxWaveCount");
}

bool IsMvMWaveRunning()
{
    int res = GetMvMResource();
    if (res == -1 || GetEntProp(res, Prop_Send, "m_nMannVsMachineMaxWaveCount") <= 0)
        return false;
    return GetEntProp(res, Prop_Send, "m_bMannVsMachineBetweenWaves") == 0;
}

public Action Command_MvMMenu(int client, int args)
{
    if (client == 0)
    {
        ReplyMvM(client, true, "The !mvm menu is only available in game.");
        return Plugin_Handled;
    }
    if (!CanUseMvMCommand(client))
        return Plugin_Handled;

    ShowMvMMenu(client);
    return Plugin_Handled;
}

void ShowMvMMenu(int client)
{
    Menu menu = new Menu(MvMMenuHandler);

    int total = GetMvMWaveTotal();
    if (total > 0)
        menu.SetTitle("Mann vs. Machine (Wave %d/%d)", GetMvMWave(), total);
    else
        menu.SetTitle("Mann vs. Machine");

    menu.ExitBackButton = true;

    bool waveRunning = IsMvMWaveRunning();
    if (waveRunning)
        menu.AddItem("wave_restart", "Restart Wave");
    else
        menu.AddItem("wave_start", "Start Wave");

    menu.AddItem("wave", "Jump to Wave");
    menu.AddItem("mission", "Change Mission");
    menu.AddItem("cash", "Give / Take Cash");
    menu.AddItem("collect_cash", "Collect All Cash");
    // A page holds seven items. There are no tanks between waves, when the
    // bomb path is picked, so one item makes room for the other.
    bool canPickBombPath = CanPickMvMBombPath();
    if (canPickBombPath)
        menu.AddItem("bomb_path", "Bomb Path");
    if (waveRunning || !canPickBombPath)
        menu.AddItem("kill_tank", "Kill Tank");
    menu.AddItem("panic", "Panic (Destroy All Robots & Tanks)");
    menu.Display(client, 30);
}

public int MvMMenuHandler(Menu menu, MenuAction action, int param1, int param2)
{
    if (action == MenuAction_Select)
    {
        if (!CanUseMvMCommand(param1))
            return 0;

        char info[32];
        menu.GetItem(param2, info, sizeof(info));

        if (StrEqual(info, "wave_start"))
        {
            Command_MvMWaveStart(param1, 0);
        }
        else if (StrEqual(info, "wave_restart"))
        {
            ShowMvMConfirmMenu(param1, "wave_restart", "Restart the current wave?");
        }
        else if (StrEqual(info, "wave"))
        {
            ShowMvMWaveMenu(param1);
        }
        else if (StrEqual(info, "mission"))
        {
            ArrayList missions = GetMvMMissions();
            if (missions.Length == 0)
            {
                ReplyMvM(param1, true, "No missions were found for this map.");
                ShowMvMMenu(param1);
            }
            else
            {
                ShowMvMMissions(param1, missions, "Change Mission", true);
            }
            delete missions;
        }
        else if (StrEqual(info, "cash"))
        {
            ShowMvMCashTargetMenu(param1);
        }
        else if (StrEqual(info, "collect_cash"))
        {
            Command_MvMCollectCash(param1, 0);
        }
        else if (StrEqual(info, "bomb_path"))
        {
            OpenMvMBombPathMenu(param1);
        }
        else if (StrEqual(info, "kill_tank"))
        {
            ShowMvMKillTankMenu(param1);
        }
        else if (StrEqual(info, "panic"))
        {
            ShowMvMConfirmMenu(param1, "panic", "Destroy all robots and tanks?");
        }
    }
    else if (action == MenuAction_Cancel && param2 == MenuCancel_ExitBack)
    {
        if (IsOwner(param1))
            ShowOwnerAdminMenu(param1);
    }
    else if (action == MenuAction_End)
    {
        delete menu;
    }
    return 0;
}

// The Bomb Path Picker refuses to open during a wave unless its CVar allows it.
bool CanPickMvMBombPath()
{
    if (!CommandExists(MVM_BOMB_PATH_COMMAND))
        return false;
    if (!IsMvMWaveRunning())
        return true;

    ConVar allowMidwave = FindConVar(MVM_BOMB_PATH_MIDWAVE_CVAR);
    return allowMidwave != null && allowMidwave.BoolValue;
}

void OpenMvMBombPathMenu(int client)
{
    if (!CanPickMvMBombPath())
    {
        ReplyMvM(client, true, "The bomb path cannot be changed during a wave.");
        return;
    }

    float wait = g_fMvMBombPathReadyAt - GetGameTime();
    if (wait > 0.0)
    {
        int seconds = RoundToCeil(wait);
        ReplyMvM(
            client, true, "The map is still choosing a bomb path. Try again in %d second%s.",
            seconds, seconds == 1 ? "" : "s"
        );
        ShowMvMMenu(client);
        return;
    }

    FakeClientCommandEx(client, MVM_BOMB_PATH_COMMAND);
}

void ShowMvMConfirmMenu(int client, const char[] actionName, const char[] title)
{
    Menu menu = new Menu(MvMConfirmMenuHandler);
    menu.SetTitle("%s", title);
    menu.ExitBackButton = true;
    menu.AddItem("cancel", "No, go back");
    menu.AddItem(actionName, "Yes, continue");
    menu.Display(client, 30);
}

public int MvMConfirmMenuHandler(Menu menu, MenuAction action, int param1, int param2)
{
    if (action == MenuAction_Select)
    {
        if (!CanUseMvMCommand(param1))
            return 0;

        char info[32];
        menu.GetItem(param2, info, sizeof(info));

        if (StrEqual(info, "wave_restart"))
            Command_MvMWaveRestart(param1, 0);
        else if (StrEqual(info, "panic"))
            Command_MvMPanic(param1, 0);
        else
            ShowMvMMenu(param1);
    }
    else if (action == MenuAction_Cancel && param2 == MenuCancel_ExitBack)
    {
        if (CanUseMvMCommand(param1))
            ShowMvMMenu(param1);
    }
    else if (action == MenuAction_End)
    {
        delete menu;
    }
    return 0;
}

void ShowMvMWaveMenu(int client)
{
    int total = GetMvMWaveTotal();
    if (total < 1)
    {
        ReplyMvM(client, true, "This mission has no waves.");
        ShowMvMMenu(client);
        return;
    }

    int current = GetMvMWave();
    Menu menu = new Menu(MvMWaveMenuHandler);
    menu.SetTitle("Jump to Wave");
    menu.ExitBackButton = true;

    char info[8];
    char label[32];
    for (int wave = 1; wave <= total; wave++)
    {
        IntToString(wave, info, sizeof(info));
        Format(label, sizeof(label), "Wave %d%s", wave, wave == current ? " (current)" : "");
        menu.AddItem(info, label);
    }

    menu.Display(client, 30);
}

public int MvMWaveMenuHandler(Menu menu, MenuAction action, int param1, int param2)
{
    if (action == MenuAction_Select)
    {
        if (!CanUseMvMCommand(param1))
            return 0;

        char info[8];
        menu.GetItem(param2, info, sizeof(info));
        JumpToMvMWave(param1, StringToInt(info));
    }
    else if (action == MenuAction_Cancel && param2 == MenuCancel_ExitBack)
    {
        if (CanUseMvMCommand(param1))
            ShowMvMMenu(param1);
    }
    else if (action == MenuAction_End)
    {
        delete menu;
    }
    return 0;
}

void ShowMvMCashTargetMenu(int client)
{
    Menu menu = new Menu(MvMCashTargetMenuHandler);
    menu.SetTitle("Give / Take Cash - Target");
    menu.ExitBackButton = true;
    menu.AddItem("all", "Everyone on RED");

    char info[16];
    char label[MAX_NAME_LENGTH + 24];
    for (int i = 1; i <= MaxClients; i++)
    {
        if (!IsMvMDefender(i))
            continue;

        IntToString(GetClientUserId(i), info, sizeof(info));
        Format(label, sizeof(label), "%N ($%d)", i, GetEntProp(i, Prop_Send, "m_nCurrency"));
        menu.AddItem(info, label);
    }

    menu.Display(client, 30);
}

public int MvMCashTargetMenuHandler(Menu menu, MenuAction action, int param1, int param2)
{
    if (action == MenuAction_Select)
    {
        if (!CanUseMvMCommand(param1))
            return 0;

        char info[16];
        menu.GetItem(param2, info, sizeof(info));
        ShowMvMCashAmountMenu(param1, info);
    }
    else if (action == MenuAction_Cancel && param2 == MenuCancel_ExitBack)
    {
        if (CanUseMvMCommand(param1))
            ShowMvMMenu(param1);
    }
    else if (action == MenuAction_End)
    {
        delete menu;
    }
    return 0;
}

void ShowMvMCashAmountMenu(int client, const char[] targetInfo)
{
    Menu menu = new Menu(MvMCashAmountMenuHandler);

    if (StrEqual(targetInfo, "all"))
    {
        menu.SetTitle("Cash - Everyone on RED");
    }
    else
    {
        int target = GetClientOfUserId(StringToInt(targetInfo));
        if (!IsMvMDefender(target))
        {
            delete menu;
            ReplyMvM(client, true, "That player is no longer on RED.");
            ShowMvMCashTargetMenu(client);
            return;
        }
        menu.SetTitle("Cash - %N ($%d)", target, GetEntProp(target, Prop_Send, "m_nCurrency"));
    }

    menu.ExitBackButton = true;

    static const int amounts[] = {500, 1000, 2500, 5000, -500, -1000, -5000};
    static const char labels[][] = {"+$500", "+$1,000", "+$2,500", "+$5,000", "-$500", "-$1,000", "-$5,000"};
    char info[32];
    for (int i = 0; i < sizeof(amounts); i++)
    {
        Format(info, sizeof(info), "%s:%d", targetInfo, amounts[i]);
        menu.AddItem(info, labels[i]);
    }

    menu.Display(client, 30);
}

public int MvMCashAmountMenuHandler(Menu menu, MenuAction action, int param1, int param2)
{
    if (action == MenuAction_Select)
    {
        if (!CanUseMvMCommand(param1))
            return 0;

        char info[32];
        menu.GetItem(param2, info, sizeof(info));

        char targetInfo[16];
        int sep = FindCharInString(info, ':');
        if (sep <= 0 || sep >= sizeof(targetInfo))
            return 0;

        strcopy(targetInfo, sizeof(targetInfo), info);
        targetInfo[sep] = '\0';

        int signedAmount = StringToInt(info[sep + 1]);
        bool remove = signedAmount < 0;
        int amount = remove ? -signedAmount : signedAmount;
        if (amount < 1 || amount > MAX_MVM_CASH)
            return 0;

        int targets[MAXPLAYERS + 1];
        int targetCount = 0;
        bool everyone = StrEqual(targetInfo, "all");
        if (everyone)
        {
            for (int i = 1; i <= MaxClients; i++)
            {
                if (IsMvMDefender(i))
                    targets[targetCount++] = i;
            }
        }
        else
        {
            int target = GetClientOfUserId(StringToInt(targetInfo));
            if (!IsMvMDefender(target))
            {
                ReplyMvM(param1, true, "That player is no longer on RED.");
                ShowMvMCashTargetMenu(param1);
                return 0;
            }
            targets[targetCount++] = target;
        }

        ApplyMvMCash(param1, remove, amount, everyone, targets, targetCount);
        ShowMvMCashAmountMenu(param1, targetInfo);
    }
    else if (action == MenuAction_Cancel && param2 == MenuCancel_ExitBack)
    {
        if (CanUseMvMCommand(param1))
            ShowMvMCashTargetMenu(param1);
    }
    else if (action == MenuAction_End)
    {
        delete menu;
    }
    return 0;
}

void ShowMvMKillTankMenu(int client)
{
    Menu menu = new Menu(MvMKillTankMenuHandler);
    menu.SetTitle("Kill Tank");
    menu.ExitBackButton = true;

    int count = 0;
    int entity = -1;
    char info[16];
    char label[64];
    while ((entity = FindEntityByClassname(entity, "tank_boss")) != -1)
    {
        count++;
        IntToString(EntIndexToEntRef(entity), info, sizeof(info));
        Format(
            label, sizeof(label), "Tank %d (%d / %d HP)",
            count,
            GetEntProp(entity, Prop_Data, "m_iHealth"),
            GetEntProp(entity, Prop_Data, "m_iMaxHealth")
        );
        menu.AddItem(info, label);
    }

    if (count == 0)
    {
        delete menu;
        ReplyMvM(client, false, "There are no tanks on the map.");
        ShowMvMMenu(client);
        return;
    }

    menu.Display(client, 30);
}

public int MvMKillTankMenuHandler(Menu menu, MenuAction action, int param1, int param2)
{
    if (action == MenuAction_Select)
    {
        if (!CanUseMvMCommand(param1))
            return 0;

        char info[16];
        menu.GetItem(param2, info, sizeof(info));

        int entity = EntRefToEntIndex(StringToInt(info));
        char className[32];
        if (entity != INVALID_ENT_REFERENCE && IsValidEntity(entity)
            && GetEntityClassname(entity, className, sizeof(className))
            && StrEqual(className, "tank_boss"))
        {
            DestroyMvMEntity(entity);
            AnnounceMvM(param1, "Destroyed a tank.");
        }
        else
        {
            ReplyMvM(param1, false, "That tank is already gone.");
        }
    }
    else if (action == MenuAction_Cancel && param2 == MenuCancel_ExitBack)
    {
        if (CanUseMvMCommand(param1))
            ShowMvMMenu(param1);
    }
    else if (action == MenuAction_End)
    {
        delete menu;
    }
    return 0;
}

public Action Command_MvMWave(int client, int args)
{
    if (!CanUseMvMCommand(client))
        return Plugin_Handled;

    char value[8];
    if (args == 1)
        GetCmdArg(1, value, sizeof(value));

    int total = GetMvMWaveTotal();
    int wave = IsDecimalNumber(value, 3) ? StringToInt(value) : 0;
    if (wave < 1 || wave > total)
    {
        ReplyMvM(client, true, "Usage: !wave <1-%d>. This is wave %d.", total, GetMvMWave());
        return Plugin_Handled;
    }

    JumpToMvMWave(client, wave);
    return Plugin_Handled;
}

void JumpToMvMWave(int client, int wave)
{
    int total = GetMvMWaveTotal();
    if (wave < 1 || wave > total)
    {
        ReplyMvM(client, true, "Wave %d is out of range (1-%d).", wave, total);
        return;
    }

    // The game's own command does all of it, but wants sv_cheats, so its
    // cheat flag is off while it runs. ServerCommand only queues a command,
    // and the queue runs in order, so the second one puts the flag back as
    // soon as the first is done. The 1 gives players all the money of the
    // waves before this one.
    int flags = GetCommandFlags(MVM_JUMP_COMMAND);
    if (flags == INVALID_FCVAR_FLAGS)
    {
        ReplyMvM(client, true, "The game's wave command is unavailable.");
        return;
    }
    g_bMvMWaveJump = true;
    SetCommandFlags(MVM_JUMP_COMMAND, flags & ~FCVAR_CHEAT);
    ServerCommand("%s %d 1", MVM_JUMP_COMMAND, wave);
    ServerCommand("sm_summon_wave_jump_done");

    AnnounceMvM(client, "Changing to wave %d of %d.", wave, total);
}

public Action Command_MvMWaveJumpDone(int args)
{
    g_bMvMWaveJump = false;
    int flags = GetCommandFlags(MVM_JUMP_COMMAND);
    if (flags != INVALID_FCVAR_FLAGS)
        SetCommandFlags(MVM_JUMP_COMMAND, flags | FCVAR_CHEAT);
    return Plugin_Handled;
}

public Action Command_MvMWaveStart(int client, int args)
{
    if (!CanUseMvMCommand(client))
        return Plugin_Handled;

    if (IsMvMWaveRunning())
    {
        ReplyMvM(client, true, "Wave %d is already running.", GetMvMWave());
        return Plugin_Handled;
    }

    // Between waves, a restart starts the next wave without the ready-up.
    ServerCommand("mp_restartgame_immediate 1");
    AnnounceMvM(client, "Starting wave %d.", GetMvMWave());
    return Plugin_Handled;
}

public Action Command_MvMWaveRestart(int client, int args)
{
    if (!CanUseMvMCommand(client))
        return Plugin_Handled;

    if (!IsMvMWaveRunning())
    {
        ReplyMvM(client, true, "No wave is running. Use !wave_start to start wave %d.", GetMvMWave());
        return Plugin_Handled;
    }

    // During a wave, a restart does the same as losing it.
    ServerCommand("mp_restartgame_immediate 1");
    AnnounceMvM(client, "Restarting wave %d.", GetMvMWave());
    return Plugin_Handled;
}

public Action Command_MvMAddCash(int client, int args)
{
    HandleMvMCashCommand(client, args, false);
    return Plugin_Handled;
}

public Action Command_MvMRemoveCash(int client, int args)
{
    HandleMvMCashCommand(client, args, true);
    return Plugin_Handled;
}

void HandleMvMCashCommand(int client, int args, bool remove)
{
    if (!CanUseMvMCommand(client))
        return;

    // The amount comes last, so a name with spaces needs no quotes.
    char value[8];
    if (args >= 1)
        GetCmdArg(args, value, sizeof(value));
    int amount = IsDecimalNumber(value, 5) ? StringToInt(value) : 0;
    if (amount < 1 || amount > MAX_MVM_CASH)
    {
        ReplyMvM(
            client, true, "Usage: !%s [player] <1-%d>. Without a player, everyone on RED %s it.",
            remove ? "removecash" : "addcash", MAX_MVM_CASH, remove ? "loses" : "gets"
        );
        return;
    }

    int targets[MAXPLAYERS + 1];
    int targetCount = 0;
    bool everyone = args == 1;
    if (everyone)
    {
        for (int i = 1; i <= MaxClients; i++)
        {
            if (IsMvMDefender(i))
                targets[targetCount++] = i;
        }
    }
    else
    {
        targetCount = FindMvMCashTargets(client, args - 1, targets, sizeof(targets));
        if (targetCount < 0)
            return;
        if (targetCount == 0)
        {
            ReplyMvM(client, true, "Only players on RED can %s cash.", remove ? "lose" : "get");
            return;
        }
    }

    ApplyMvMCash(client, remove, amount, everyone, targets, targetCount);
}

void ApplyMvMCash(int client, bool remove, int amount, bool everyone, const int[] targets, int targetCount)
{
    int changes[MAXPLAYERS + 1];
    int mostTaken = 0;
    bool same = true;
    for (int i = 0; i < targetCount; i++)
    {
        changes[i] = ChangeMvMCash(targets[i], remove ? -amount : amount);
        if (-changes[i] > mostTaken)
            mostTaken = -changes[i];
        if (changes[i] != changes[0])
            same = false;
    }
    if (remove && mostTaken == 0)
    {
        ReplyMvM(client, true, "There is no unspent cash to remove.");
        return;
    }

    // Players who join RED later also get the cash that others already spent,
    // so take no more from them than from anyone here.
    int counted = 0;
    if (everyone)
        counted = CountMvMTeamCash(remove ? -mostTaken : amount);
    for (int i = 0; i < targetCount; i++)
        CountMvMPlayerCash(targets[i], changes[i] - counted);

    char who[MAX_NAME_LENGTH];
    if (everyone)
        strcopy(who, sizeof(who), "Everyone on RED");
    else if (targetCount == 1)
        GetClientName(targets[0], who, sizeof(who));
    else
        Format(who, sizeof(who), "%d players each", targetCount);

    if (remove)
        AnnounceMvM(client, "%s lost %s$%d.", who, same ? "" : "up to ", mostTaken);
    else
        AnnounceMvM(client, "%s got $%d.", who, amount);
}

// Finds the players on RED that the first nameArgs arguments name together.
// Returns how many, or -1 after telling the caller that nobody matches.
int FindMvMCashTargets(int client, int nameArgs, int[] targets, int maxTargets)
{
    char pattern[MAX_TARGET_LENGTH];
    for (int i = 1; i <= nameArgs; i++)
    {
        char part[MAX_TARGET_LENGTH];
        GetCmdArg(i, part, sizeof(part));
        Format(pattern, sizeof(pattern), "%s%s%s", pattern, i > 1 ? " " : "", part);
    }

    char targetName[MAX_TARGET_LENGTH];
    bool isTranslated;
    int found = ProcessTargetString(
        pattern, client, targets, maxTargets, COMMAND_FILTER_NO_IMMUNITY,
        targetName, sizeof(targetName), isTranslated
    );
    if (found <= 0)
    {
        ReplyToTargetError(client, found);
        return -1;
    }

    int defenders = 0;
    for (int i = 0; i < found; i++)
    {
        if (IsMvMDefender(targets[i]))
            targets[defenders++] = targets[i];
    }
    return defenders;
}

public Action Command_MvMCollectCash(int client, int args)
{
    if (!CanUseMvMCommand(client))
        return Plugin_Handled;

    int amount;
    if (CollectMvMCash(client, amount))
        AnnounceMvM(client, "Collected $%d.", amount);
    else if (amount > 0)
        ReplyMvM(client, true, "Someone on RED must be alive to collect the cash.");
    else
        ReplyMvM(client, false, "There is no cash to collect.");
    return Plugin_Handled;
}

// Moves all cash on the map to a player on RED, who picks it up. The game
// then shares it out and counts it like any other cash. Gets how much was on
// the map, and returns false if there was none or nobody can pick it up.
bool CollectMvMCash(int client, int &amount)
{
    amount = GetEntProp(GetMvMResource(), Prop_Send, "m_nMvMWorldMoney");
    if (amount <= 0)
        return false;

    int collector = 0;
    if (CanCollectMvMCash(client))
        collector = client;
    for (int i = 1; i <= MaxClients && collector == 0; i++)
    {
        if (CanCollectMvMCash(i))
            collector = i;
    }
    if (collector == 0)
        return false;

    float position[3];
    GetClientAbsOrigin(collector, position);
    position[2] += 20.0;

    int pack = -1;
    while ((pack = FindEntityByClassname(pack, "item_currencypack*")) != -1)
        TeleportEntity(pack, position, NULL_VECTOR, NULL_VECTOR);
    return true;
}

// Bots cannot pick up cash.
bool CanCollectMvMCash(int client)
{
    return IsMvMDefender(client) && !IsFakeClient(client) && IsPlayerAlive(client);
}

bool IsMvMDefender(int client)
{
    return client > 0 && IsClientInGame(client) && GetClientTeam(client) == TF_TEAM_RED;
}

public Action Command_MvMPanic(int client, int args)
{
    if (!CanUseMvMCommand(client))
        return Plugin_Handled;

    int robots = 0;
    for (int i = 1; i <= MaxClients; i++)
    {
        if (IsClientInGame(i) && IsFakeClient(i) && GetClientTeam(i) == TF_TEAM_BLUE && IsPlayerAlive(i))
        {
            ForcePlayerSuicide(i);
            robots++;
        }
    }

    int tanks = DestroyMvMEntities("tank_boss");
    DestroyMvMEntities("obj_sentrygun");
    DestroyMvMEntities("obj_dispenser");
    DestroyMvMEntities("obj_teleporter");

    AnnounceMvM(
        client, "Destroyed %d robot%s and %d tank%s.",
        robots, robots == 1 ? "" : "s",
        tanks, tanks == 1 ? "" : "s"
    );

    // They dropped their cash where they stood, so collect it as well.
    CreateTimer(0.1, Timer_MvMPanicCash, client == 0 ? 0 : GetClientUserId(client), TIMER_FLAG_NO_MAPCHANGE);
    return Plugin_Handled;
}

public Action Timer_MvMPanicCash(Handle timer, int userId)
{
    if (!IsMannVsMachine() || GetMvMResource() == -1)
        return Plugin_Stop;

    int client = GetClientOfUserId(userId);
    int amount;
    if (CollectMvMCash(client, amount))
        AnnounceMvM(client, "Collected $%d.", amount);
    return Plugin_Stop;
}

int DestroyMvMEntities(const char[] className)
{
    int destroyed = 0;
    int entity = -1;
    while ((entity = FindEntityByClassname(entity, className)) != -1)
    {
        if (GetEntProp(entity, Prop_Send, "m_iTeamNum") == TF_TEAM_RED)
            continue;

        DestroyMvMEntity(entity);
        destroyed++;
    }
    return destroyed;
}

// Tanks and buildings both have this input. Destroyed this way, a tank
// explodes and drops its cash as if players had destroyed it.
void DestroyMvMEntity(int entity)
{
    SetVariantInt(MVM_DESTROY_DAMAGE);
    AcceptEntityInput(entity, "RemoveHealth", entity, entity);
}

public Action Command_MvMKillTank(int client, int args)
{
    if (!CanUseMvMCommand(client))
        return Plugin_Handled;

    char value[8];
    if (args >= 1)
        GetCmdArg(1, value, sizeof(value));
    int wanted = IsDecimalNumber(value, 3) ? StringToInt(value) : 0;
    if (args > 1 || (args == 1 && wanted < 1))
    {
        ReplyMvM(client, true, "Usage: !kill_tank [number]. Without a number, it lists the tanks.");
        return Plugin_Handled;
    }

    int count = 0;
    int entity = -1;
    while ((entity = FindEntityByClassname(entity, "tank_boss")) != -1)
    {
        count++;
        if (args == 0)
        {
            ReplyMvM(
                client, false, "Tank %d: %d of %d health",
                count,
                GetEntProp(entity, Prop_Data, "m_iHealth"),
                GetEntProp(entity, Prop_Data, "m_iMaxHealth")
            );
        }
        else if (count == wanted)
        {
            DestroyMvMEntity(entity);
            AnnounceMvM(client, "Destroyed tank %d.", wanted);
            return Plugin_Handled;
        }
    }

    if (count == 0)
        ReplyMvM(client, false, "There are no tanks on the map.");
    else if (args == 1)
        ReplyMvM(client, true, "There is no tank %d. Use !kill_tank to list them.", wanted);
    return Plugin_Handled;
}

public Action Command_MvMMission(int client, int args)
{
    if (!CanUseMvMCommand(client))
        return Plugin_Handled;

    ArrayList missions = GetMvMMissions();
    if (missions.Length == 0)
    {
        ReplyMvM(client, true, "No missions were found for this map.");
    }
    else if (args == 0)
    {
        ShowMvMMissions(client, missions, "Change Mission");
    }
    else
    {
        char name[MAX_MAP_NAME_LENGTH];
        GetCmdArg(1, name, sizeof(name));
        ArrayList matches = FindMvMMissions(missions, name);
        if (args > 1 || matches.Length == 0)
        {
            ReplyMvM(client, true, "No mission matches that name. Use !mission to list this map's missions.");
        }
        else if (matches.Length == 1)
        {
            char mission[MAX_MAP_NAME_LENGTH];
            matches.GetString(0, mission, sizeof(mission));
            ChangeMvMMission(client, mission);
        }
        else
        {
            char title[MAX_MAP_NAME_LENGTH + 32];
            Format(title, sizeof(title), "Missions matching \"%s\"", name);
            ShowMvMMissions(client, matches, title);
        }
        delete matches;
    }
    delete missions;
    return Plugin_Handled;
}

// Lists the current map's missions as population file names without ".pop",
// the map's default one first. Like the game's own mission vote, this takes
// every file named after the map and every file packed into the map.
ArrayList GetMvMMissions()
{
    char mapName[PLATFORM_MAX_PATH];
    GetCurrentMap(mapName, sizeof(mapName));

    ArrayList missions = new ArrayList(ByteCountToCells(MAX_MAP_NAME_LENGTH));
    AddMvMMissions(missions, mapName, "GAME", true);
    AddMvMMissions(missions, mapName, "BSP", false);
    missions.Sort(Sort_Ascending, Sort_String);

    int normal = FindMapNameInList(missions, mapName);
    if (normal > 0)
    {
        missions.Erase(normal);
        missions.ShiftUp(0);
        missions.SetString(0, mapName);
    }
    return missions;
}

void AddMvMMissions(ArrayList missions, const char[] mapName, const char[] pathId, bool mapPrefixOnly)
{
    DirectoryListing directory = OpenDirectory("scripts/population", true, pathId);
    if (directory == null)
        return;

    int mapNameLength = strlen(mapName);
    char fileName[PLATFORM_MAX_PATH];
    FileType type;
    while (directory.GetNext(fileName, sizeof(fileName), type))
    {
        int length = strlen(fileName) - 4;
        if (type != FileType_File || length < 1 || !StrEqual(fileName[length], ".pop", false))
            continue;
        fileName[length] = '\0';

        // The name goes into a server command, and anyone can make a map.
        if (!IsSafeMapName(fileName))
            continue;
        // Hide Summon-staged custom revisions from !mission and manual selection.
        if (StrContains(fileName, "_summon_", false) != -1)
            continue;
        if (mapPrefixOnly
            && (strncmp(fileName, mapName, mapNameLength, false) != 0
                || (fileName[mapNameLength] != '\0' && fileName[mapNameLength] != '_')))
            continue;
        if (FindMapNameInList(missions, fileName) == -1)
            missions.PushString(fileName);
    }
    delete directory;
}

// Gets the name the game uses for a mission: "normal" for the map's default
// one, and otherwise the part after the map's name.
void GetMvMMissionLabel(const char[] mission, char[] label, int labelSize)
{
    char mapName[PLATFORM_MAX_PATH];
    GetCurrentMap(mapName, sizeof(mapName));
    int length = strlen(mapName);

    if (StrEqual(mission, mapName, false))
        strcopy(label, labelSize, "normal");
    else if (strncmp(mission, mapName, length, false) == 0 && mission[length] == '_')
        strcopy(label, labelSize, mission[length + 1]);
    else
        strcopy(label, labelSize, mission);
}

// Finds the mission by its full name or label, or else every mission whose
// label contains the name.
ArrayList FindMvMMissions(ArrayList missions, const char[] name)
{
    ArrayList matches = new ArrayList(ByteCountToCells(MAX_MAP_NAME_LENGTH));
    char mission[MAX_MAP_NAME_LENGTH];
    char label[MAX_MAP_NAME_LENGTH];
    for (int i = 0; i < missions.Length; i++)
    {
        missions.GetString(i, mission, sizeof(mission));
        GetMvMMissionLabel(mission, label, sizeof(label));
        if (StrEqual(mission, name, false) || StrEqual(label, name, false))
        {
            matches.Clear();
            matches.PushString(mission);
            break;
        }
        if (StrContains(label, name, false) != -1)
            matches.PushString(mission);
    }
    return matches;
}

void GetCurrentMvMMission(char[] mission, int missionSize)
{
    char path[PLATFORM_MAX_PATH];
    GetEntPropString(GetMvMResource(), Prop_Send, "m_iszMvMPopfileName", path, sizeof(path));
    if (path[0] != '\0' && StrEqual(path, g_sCustomMvMShownFile))
    {
        strcopy(mission, missionSize, g_sCustomMvMShownMission);
        return;
    }
    ReplaceString(path, sizeof(path), ".pop", "", false);
    strcopy(mission, missionSize, path[FindCharInString(path, '/', true) + 1]);
}

void ShowMvMMissions(int client, ArrayList missions, const char[] title, bool backToMvM = false)
{
    char current[MAX_MAP_NAME_LENGTH];
    GetCurrentMvMMission(current, sizeof(current));

    Menu menu = null;
    if (client != 0)
    {
        menu = new Menu(MvMMissionMenuHandler);
        menu.SetTitle("%s", title);
        if (backToMvM)
            menu.ExitBackButton = true;
    }

    char mission[MAX_MAP_NAME_LENGTH];
    char label[MAX_MAP_NAME_LENGTH + 16];
    for (int i = 0; i < missions.Length; i++)
    {
        missions.GetString(i, mission, sizeof(mission));
        GetMvMMissionLabel(mission, label, sizeof(label));
        if (StrEqual(mission, current, false))
            StrCat(label, sizeof(label), " (current)");

        if (menu != null)
            menu.AddItem(mission, label);
        else
            PrintToServer("[summon] Mission: %s", label);
    }

    if (menu != null)
        menu.Display(client, 30);
}

public int MvMMissionMenuHandler(Menu menu, MenuAction action, int param1, int param2)
{
    if (action == MenuAction_Select)
    {
        // The map or the owner can have changed while the menu was open.
        if (!CanUseMvMCommand(param1))
            return 0;

        char mission[MAX_MAP_NAME_LENGTH];
        menu.GetItem(param2, mission, sizeof(mission));
        ArrayList missions = GetMvMMissions();
        bool exists = FindMapNameInList(missions, mission) != -1;
        delete missions;

        if (exists)
            ChangeMvMMission(param1, mission);
        else
            ReplyMvM(param1, true, "That mission is for another map.");
    }
    else if (action == MenuAction_Cancel && param2 == MenuCancel_ExitBack)
    {
        if (CanUseMvMCommand(param1))
            ShowMvMMenu(param1);
    }
    else if (action == MenuAction_End)
    {
        delete menu;
    }
    return 0;
}

// mission must come from GetMvMMissions.
void ChangeMvMMission(int client, const char[] mission)
{
    char label[MAX_MAP_NAME_LENGTH];
    GetMvMMissionLabel(mission, label, sizeof(label));
    ServerCommand("tf_mvm_popfile \"%s\"", mission);
    AnnounceMvM(client, "Changing the mission to %s.", label);
}

// ----------------------------------------------------------------------------
// Given and taken cash
//
// The game keeps no record of cash that a plugin gives or takes. It works out
// each player's cash again from what the team collected and the player spent:
// when a wave is restarted, lost, or changed, when a player joins RED, and
// when they refund their upgrades. Summon makes its own changes again each
// time.
// ----------------------------------------------------------------------------

int ClampMvMCash(int amount, int lowest)
{
    if (amount > MAX_MVM_CASH)
        return MAX_MVM_CASH;
    return amount < lowest ? lowest : amount;
}

// Gives a player cash, or takes it when the amount is below zero. Returns how
// much their cash really changed, since it stays between 0 and the game's
// limit.
int ChangeMvMCash(int client, int amount)
{
    int before = GetEntProp(client, Prop_Send, "m_nCurrency");
    int after = ClampMvMCash(before + amount, 0);
    SetEntProp(client, Prop_Send, "m_nCurrency", after);
    return after - before;
}

// Returns how much the count changed, which its limit can make less than the
// amount. The players' own counts make up for the rest.
int CountMvMTeamCash(int amount)
{
    int before = g_iMvMTeamCash;
    g_iMvMTeamCash = ClampMvMCash(before + amount, -MAX_MVM_CASH);
    return g_iMvMTeamCash - before;
}

void CountMvMPlayerCash(int client, int amount)
{
    char key[32];
    GetMvMCashKey(client, key, sizeof(key));
    int count = 0;
    g_mMvMPlayerCash.GetValue(key, count);
    count += amount;
    if (count == 0)
        g_mMvMPlayerCash.Remove(key);
    else
        g_mMvMPlayerCash.SetValue(key, count);
}

// Keyed by account, so the count still applies to players who reconnect.
void GetMvMCashKey(int client, char[] key, int keySize)
{
    if (IsFakeClient(client) || !GetClientAuthId(client, AuthId_SteamID64, key, keySize))
        Format(key, keySize, "userid %d", GetClientUserId(client));
}

void ClearMvMCash()
{
    g_iMvMTeamCash = 0;
    g_mMvMPlayerCash.Clear();
}

// Call this once each time the game has worked out the player's cash again.
void RestoreMvMCash(int client)
{
    g_bMvMCashPending[client] = false;

    char key[32];
    GetMvMCashKey(client, key, sizeof(key));
    int amount = 0;
    g_mMvMPlayerCash.GetValue(key, amount);
    amount += g_iMvMTeamCash;
    if (amount == 0)
        return;

    // After a lost wave, a player can have less cash than was taken. The rest
    // is forgiven, or it would come out of cash they collect later.
    int change = ChangeMvMCash(client, amount);
    if (change > amount)
        CountMvMPlayerCash(client, change - amount);
}

void RestoreMvMTeamCash()
{
    for (int i = 1; i <= MaxClients; i++)
    {
        if (IsMvMDefender(i))
            RestoreMvMCash(i);
    }
}

bool HasMvMCashChanges()
{
    return (g_iMvMTeamCash != 0 || g_mMvMPlayerCash.Size > 0) && IsMannVsMachine();
}

public void Event_MvMRoundStart(Event event, const char[] name, bool dontBroadcast)
{
    g_fMvMBombPathReadyAt = GetGameTime() + MVM_BOMB_PATH_DELAY;

    if (HasMvMCashChanges())
        RestoreMvMTeamCash();
}

public void Event_MvMWaveComplete(Event event, const char[] name, bool dontBroadcast)
{
    g_fMvMBombPathReadyAt = GetGameTime() + MVM_BOMB_PATH_DELAY;
}

// Fired when the wave is changed and when a mission is loaded.
public void Event_MvMResetStats(Event event, const char[] name, bool dontBroadcast)
{
    if (!HasMvMCashChanges())
        return;

    // A mission starts over at its first wave, and so does the cash.
    if (!g_bMvMWaveJump && GetMvMResource() != -1 && GetMvMWave() <= 1)
        ClearMvMCash();
    else
        RestoreMvMTeamCash();
}

public void Event_MvMPlayerTeam(Event event, const char[] name, bool dontBroadcast)
{
    if (event.GetInt("team") != TF_TEAM_RED || event.GetBool("disconnect") || !HasMvMCashChanges())
        return;

    // The game can still set the player's cash after this event.
    int userId = event.GetInt("userid");
    int client = GetClientOfUserId(userId);
    if (client > 0)
    {
        g_bMvMCashPending[client] = true;
        RequestFrame(Frame_MvMJoinCash, userId);
    }
}

public void Frame_MvMJoinCash(int userId)
{
    int client = GetClientOfUserId(userId);
    if (IsMvMDefender(client) && g_bMvMCashPending[client])
        RestoreMvMCash(client);
}

// The only team open to players is RED. When someone on RED picks a team again,
// the game leaves them on RED but still sets their cash, without an event to
// make Summon's changes again after. Ignoring the choice prevents that.
public Action Listener_MvMJoinTeam(int client, const char[] command, int args)
{
    if (!IsMvMDefender(client) || !HasMvMCashChanges())
        return Plugin_Continue;

    char team[16];
    GetCmdArg(1, team, sizeof(team));
    return strncmp(team, "spectate", 8, false) == 0 ? Plugin_Continue : Plugin_Handled;
}

// A refund at an upgrade station arrives as this command. The game can ignore
// it, but when it refunds the upgrades, it respawns the player at once.
public Action OnClientCommandKeyValues(int client, KeyValues kv)
{
    g_iMvMRefundClient = 0;
    g_bMvMRefunded = false;

    char section[32];
    if (HasMvMCashChanges()
        && kv.GetSectionName(section, sizeof(section))
        && StrEqual(section, "MVM_Respec", false))
        g_iMvMRefundClient = client;
    return Plugin_Continue;
}

public void OnClientCommandKeyValues_Post(int client, KeyValues kv)
{
    if (g_bMvMRefunded && client == g_iMvMRefundClient && IsMvMDefender(client))
        RestoreMvMCash(client);
    g_iMvMRefundClient = 0;
    g_bMvMRefunded = false;
}

public void Event_MvMPlayerSpawn(Event event, const char[] name, bool dontBroadcast)
{
    int client = GetClientOfUserId(event.GetInt("userid"));
    if (g_iMvMRefundClient != 0 && client == g_iMvMRefundClient)
        g_bMvMRefunded = true;
}

// ============================================================================
// SourceTV Wait
// ============================================================================

// SourceTV viewers see the game tv_delay seconds late, and a map change cuts
// off what they have not seen yet. During or after a tournament match, a map
// change waits for them to catch up, but only while someone watches SourceTV
// or a relay is connected. Demos are recorded in real time and lose nothing.
// A second changelevel during the wait changes the map at once.

bool IsRGLQoLLoaded()
{
    return FindPluginByFile("rglqol.smx") != null;
}

bool IsTournamentMatchLive()
{
    if (g_cvTournament == null || !g_cvTournament.BoolValue)
        return false;

    // Teams have not readied up yet, or the match ended and the server went
    // back to waiting for them.
    if (GameRules_GetProp("m_bAwaitingReadyRestart") || GameRules_GetProp("m_bInWaitingForPlayers"))
        return false;

    RoundState state = GameRules_GetRoundState();
    return state != RoundState_Pregame && state != RoundState_GameOver;
}

public Action Timer_MatchState(Handle timer)
{
    if (IsTournamentMatchLive())
        g_fMatchLastLiveTime = GetEngineTime();
    else
        CheckAutoHighlander();
    return Plugin_Continue;
}

// Returns how many seconds a map change must wait for SourceTV viewers to
// catch up with this map's match, or 0 if it need not wait.
int GetSTVWaitSeconds()
{
    // RGL's QoL plugin holds map changes after a match itself.
    if (IsRGLQoLLoaded())
        return 0;

    ConVar tvEnable = FindConVar("tv_enable");
    ConVar tvDelay = FindConVar("tv_delay");
    if (tvEnable == null || tvDelay == null || !tvEnable.BoolValue || tvDelay.FloatValue <= 0.0)
        return 0;

    if (IsTournamentMatchLive())
        return RoundToCeil(tvDelay.FloatValue);

    if (g_fMatchLastLiveTime <= 0.0)
        return 0;

    float remaining = g_fMatchLastLiveTime + tvDelay.FloatValue + STV_WAIT_MARGIN - GetEngineTime();
    if (remaining < 1.0)
        return 0;
    return RoundToCeil(remaining);
}

// Reads the spectators and relays connected to this server from tv_status.
// Viewers on a relay are not counted, but their relay is. Returns false if
// the output cannot be read.
bool GetSTVAudience(int &spectators, int &relays)
{
    spectators = 0;
    relays = 0;

    char status[2048];
    ServerCommandEx(status, sizeof(status), "tv_status");

    if (StrContains(status, "SourceTV not active") != -1)
        return true;

    int local = StrContains(status, "Local Slots ");
    if (local == -1)
        return false;

    int spectatorsOffset = StrContains(status[local], "Spectators ");
    if (spectatorsOffset == -1)
        return false;
    spectatorsOffset += local + strlen("Spectators ");

    int relaysOffset = StrContains(status[spectatorsOffset], "Proxies ");
    if (relaysOffset == -1)
        return false;
    relaysOffset += spectatorsOffset + strlen("Proxies ");

    return StringToIntEx(status[spectatorsOffset], spectators) > 0
        && StringToIntEx(status[relaysOffset], relays) > 0;
}

public Action Command_Changelevel(int args)
{
    if (args < 1)
        return Plugin_Continue;

    char mapName[PLATFORM_MAX_PATH];
    GetCmdArg(1, mapName, sizeof(mapName));

    // The game would quit on the new map. Every changelevel ends up here,
    // whether from the web panel, owner commands, RCON, an admin's sm_map, or
    // the next map after a match.
    char refusal[256];
    if (GetMapChangeRefusal(mapName, refusal, sizeof(refusal)))
    {
        LogMessage("[summon] Refused changelevel to %s: the server has %d slots", mapName, MaxClients);
        PrintToServer("[summon] %s", refusal);
        PrintToChatAll("\x01[\x07FF6600Summon\x01] \x07FF6666%s", refusal);
        return Plugin_Stop;
    }

    // g_bSTVWaitActive stays set until the map changes, so a second
    // changelevel, and Summon's own when the wait ends, go straight through.
    if (g_bSTVWaitActive)
        return Plugin_Continue;

    int waitSeconds = GetSTVWaitSeconds();
    if (waitSeconds <= 0)
        return Plugin_Continue;

    // mapdownloader handles a missing map and changes the level again once
    // it is downloaded.
    if (!IsMapValid(mapName))
        return Plugin_Continue;

    g_bSTVWaitActive = true;
    g_iSTVWaitStart = waitSeconds;
    g_iSTVWaitRemaining = waitSeconds;
    strcopy(g_sSTVWaitMap, sizeof(g_sSTVWaitMap), mapName);

    // Inside a command run from the command buffer, as changelevel always
    // is, ServerCommandEx returns before tv_status has printed anything.
    RequestFrame(Frame_StartSTVWait);
    return Plugin_Stop;
}

public void Frame_StartSTVWait()
{
    // Cancelled, or the map changed some other way.
    if (!g_bSTVWaitActive)
        return;

    int spectators, relays;
    if (!GetSTVAudience(spectators, relays))
    {
        LogError(
            "[summon] Could not read tv_status; changelevel to %s waits %d seconds for SourceTV",
            g_sSTVWaitMap,
            g_iSTVWaitRemaining
        );
    }
    else if (spectators == 0 && relays == 0)
    {
        LogMessage("[summon] Nobody is watching SourceTV; changelevel to %s does not wait", g_sSTVWaitMap);
        ForceChangeLevel(g_sSTVWaitMap, "Summon: nobody is watching SourceTV");
        return;
    }
    else
    {
        LogMessage(
            "[summon] Changelevel to %s waits %d seconds for %d SourceTV spectator(s) and %d relay(s)",
            g_sSTVWaitMap,
            g_iSTVWaitRemaining,
            spectators,
            relays
        );
    }

    PrintToChatAll(
        "\x01[\x07FF6600Summon\x01] Changing map to \x0799FF99%s\x01 in %d seconds so SourceTV viewers can catch up.",
        g_sSTVWaitMap,
        g_iSTVWaitRemaining
    );
    PrintToChatAll("\x01[\x07FF6600Summon\x01] Change the map again to skip the wait.");
    PrintToServer("[summon] To cancel the map change, run stopchangelevel.");
    g_hSTVWaitTimer = CreateTimer(1.0, Timer_STVWait, _, TIMER_REPEAT | TIMER_FLAG_NO_MAPCHANGE);
}

public Action Timer_STVWait(Handle timer)
{
    g_iSTVWaitRemaining--;

    if (g_iSTVWaitRemaining <= 0)
    {
        g_hSTVWaitTimer = INVALID_HANDLE;
        ForceChangeLevel(g_sSTVWaitMap, "Summon: SourceTV viewers caught up");
        return Plugin_Stop;
    }

    // tv_status also prints its output to the server console, so check only
    // every few seconds.
    int spectators, relays;
    if ((g_iSTVWaitStart - g_iSTVWaitRemaining) % 5 == 0
        && GetSTVAudience(spectators, relays)
        && spectators == 0
        && relays == 0)
    {
        g_hSTVWaitTimer = INVALID_HANDLE;
        LogMessage("[summon] SourceTV viewers left; changing level to %s", g_sSTVWaitMap);
        PrintToChatAll("\x01[\x07FF6600Summon\x01] Nobody is watching SourceTV any more. Changing map now.");
        ForceChangeLevel(g_sSTVWaitMap, "Summon: SourceTV viewers left");
        return Plugin_Stop;
    }

    // Skip reminders right after the first announcement.
    bool reminder = g_iSTVWaitRemaining == 60
        || g_iSTVWaitRemaining == 30
        || g_iSTVWaitRemaining == 10;
    if (reminder && g_iSTVWaitStart - g_iSTVWaitRemaining >= 5)
    {
        PrintToChatAll(
            "\x01[\x07FF6600Summon\x01] Changing map to \x0799FF99%s\x01 in %d seconds...",
            g_sSTVWaitMap,
            g_iSTVWaitRemaining
        );
    }

    if (g_iSTVWaitRemaining <= 5)
    {
        PrintHintTextToAll(
            "Changing map in %d second%s...",
            g_iSTVWaitRemaining,
            g_iSTVWaitRemaining == 1 ? "" : "s"
        );
    }

    return Plugin_Continue;
}

public Action Command_StopChangelevel(int args)
{
    if (!g_bSTVWaitActive)
    {
        PrintToServer("[summon] No map change is waiting for SourceTV.");
        return Plugin_Handled;
    }

    if (g_hSTVWaitTimer != INVALID_HANDLE)
    {
        KillTimer(g_hSTVWaitTimer);
        g_hSTVWaitTimer = INVALID_HANDLE;
    }
    g_bSTVWaitActive = false;

    LogMessage("[summon] Changelevel to %s cancelled", g_sSTVWaitMap);
    PrintToServer("[summon] Map change cancelled.");
    PrintToChatAll("\x01[\x07FF6600Summon\x01] \x0799FF99Map change cancelled.");
    return Plugin_Handled;
}

void DisableTVDelayMapChangeProtect()
{
    if (g_cvTVDelayMapChangeProtect != null && g_cvTVDelayMapChangeProtect.BoolValue)
        g_cvTVDelayMapChangeProtect.BoolValue = false;
}

public void ConVar_TVDelayMapChangeProtect(ConVar convar, const char[] oldValue, const char[] newValue)
{
    // RGL configs keep the protection along with RGL's own wait.
    if (!IsRGLQoLLoaded())
        DisableTVDelayMapChangeProtect();
}

// ============================================================================
// Cheats Safeguard
// ============================================================================

// Players can leave entities and scripts behind while cheats are on, and
// those keep running after cheats are turned off. The safeguard therefore
// lasts until the first map load with cheats off, which removes them.

bool IsCheatsGuardAvailable()
{
    return g_cvCheats != null && g_cvPointServerCommand != null;
}

void StartCheatsGuard()
{
    if (!g_bCheatsGuardActive)
    {
        if (!g_bCustomMvMGuardActive)
            g_cvPointServerCommand.GetString(g_sPointServerCommandRestore, sizeof(g_sPointServerCommandRestore));
        g_bCheatsGuardActive = true;
        LogMessage("[summon] sv_cheats is on; map entities and scripts cannot run server commands until a map loads with it off");
    }

    g_cvPointServerCommand.SetString(POINT_SERVERCOMMAND_DISALLOW);
}

void StopCheatsGuard()
{
    g_bCheatsGuardActive = false;
    g_cvPointServerCommand.SetString(g_sPointServerCommandRestore);
    LogMessage("[summon] sv_allow_point_servercommand restored to %s", g_sPointServerCommandRestore);
}

public void ConVar_Cheats(ConVar convar, const char[] oldValue, const char[] newValue)
{
    if (convar.BoolValue)
    {
        StartCheatsGuard();
        return;
    }

    // StAC stops itself when cheats turn on and does not come back by itself.
    Handle stac = FindPluginByFile("stac.smx");
    if (stac != null && GetPluginStatus(stac) != Plugin_Running)
        ServerCommand("sm plugins reload stac");
}

public void ConVar_PointServerCommand(ConVar convar, const char[] oldValue, const char[] newValue)
{
    if (!(g_bCheatsGuardActive || g_bCustomMvMGuardActive)
        || StrEqual(newValue, POINT_SERVERCOMMAND_DISALLOW, false))
        return;

    // A config or an admin asked for another value. It applies once the
    // safeguard ends.
    strcopy(g_sPointServerCommandRestore, sizeof(g_sPointServerCommandRestore), newValue);
    convar.SetString(POINT_SERVERCOMMAND_DISALLOW);
}

public void ConVar_MvMMaxInvaders(ConVar convar, const char[] oldValue, const char[] newValue)
{
    if (!(g_bCustomMvMActive || g_bCustomMvMGuardActive))
        return;
    if (convar.IntValue != MVM_MAX_INVADERS)
        convar.SetInt(MVM_MAX_INVADERS);
}

bool IsBlockedDuringCustomMvM(const char[] operation)
{
    return StrEqual(operation, "sv_cheats", false)
        || StrEqual(operation, "mp_forcewin", false)
        || StrEqual(operation, "bot", false)
        || strncmp(operation, "bot_", 4, false) == 0
        || strncmp(operation, "tf_bot_", 7, false) == 0
        || StrEqual(operation, "tf_mvm_popfile", false)
        || StrEqual(operation, "tf_mvm_jump_to_wave", false);
}

// ============================================================================
// Custom MvM Missions (fetch, SHA-256 verify, atomic stage, guard, watchdog)
// ============================================================================

public Action Command_MvMSync(int args)
{
    SendPlayerUpdate();
    return Plugin_Handled;
}

bool IsHexRevisionId(const char[] value)
{
    if (strlen(value) != MVM_REV_ID_LEN)
        return false;
    for (int i = 0; i < MVM_REV_ID_LEN; i++)
    {
        int c = value[i];
        bool ok = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
        if (!ok)
            return false;
    }
    return true;
}

void EnsureMvMPopulationDir()
{
    CreateDirectory("scripts", 493);       // 0755
    CreateDirectory(MVM_POP_DIR, 493);     // 0755
}

void CleanupCustomMvMFiles()
{
    DirectoryListing dir = OpenDirectory(MVM_POP_DIR);
    if (dir == null)
        return;
    char entry[PLATFORM_MAX_PATH];
    char fullPath[PLATFORM_MAX_PATH];
    FileType type;
    while (dir.GetNext(entry, sizeof(entry), type))
    {
        if (type != FileType_File)
            continue;
        if (StrContains(entry, "_summon_", false) != -1
            || strncmp(entry, ".summon_tmp_", 12, false) == 0)
        {
            Format(fullPath, sizeof(fullPath), "%s/%s", MVM_POP_DIR, entry);
            DeleteFile(fullPath);
        }
    }
    delete dir;
}

void EngageCustomMvMGuard()
{
    if (!g_bCustomMvMGuardActive)
    {
        if (g_cvPointServerCommand != null && !g_bCheatsGuardActive)
            g_cvPointServerCommand.GetString(g_sPointServerCommandRestore, sizeof(g_sPointServerCommandRestore));
        if (g_cvMvMMaxInvaders != null)
            g_iMvMMaxInvadersRestore = g_cvMvMMaxInvaders.IntValue;
        g_bCustomMvMGuardActive = true;
    }
    if (g_cvPointServerCommand != null)
        g_cvPointServerCommand.SetString(POINT_SERVERCOMMAND_DISALLOW);
    if (g_cvCheats != null && g_cvCheats.BoolValue)
        g_cvCheats.SetInt(0);
    if (g_cvMvMMaxInvaders != null && g_cvMvMMaxInvaders.IntValue != MVM_MAX_INVADERS)
        g_cvMvMMaxInvaders.SetInt(MVM_MAX_INVADERS);
}

void ResetCustomMvMState(bool keepQuarantine = false)
{
    g_bCustomMvMActive = false;
    if (g_bCustomMvMGuardActive)
    {
        g_bCustomMvMGuardActive = false;
        if (g_cvMvMMaxInvaders != null)
            g_cvMvMMaxInvaders.SetInt(g_iMvMMaxInvadersRestore);
        if (g_cvPointServerCommand != null && !g_bCheatsGuardActive)
            g_cvPointServerCommand.SetString(g_sPointServerCommandRestore);
    }

    if (g_iCustomMvMRestoreSeq > 0)
        g_iCustomMvMAckSeq = g_iCustomMvMRestoreSeq;
    g_iCustomMvMRestoreSeq = -1;
    g_sCustomMvMExpectedName[0] = '\0';
    g_sCustomMvMName[0] = '\0';
    if (!keepQuarantine)
    {
        g_sCustomMvMRevision[0] = '\0';
        strcopy(g_sCustomMvMStatus, sizeof(g_sCustomMvMStatus), "stock");
        g_sCustomMvMError[0] = '\0';
        g_bCustomMvMLoadFailed = false;
    }
}

void HandleCustomMvMDirective(JSONObject directive)
{
    if (!directive.HasKey("seq") || !directive.HasKey("action"))
        return;
    int seq = directive.GetInt("seq");
    if (seq <= g_iCustomMvMLastSeq)
        return;

    char action[16];
    directive.GetString("action", action, sizeof(action));
    char targetMap[MAX_MAP_NAME_LENGTH];
    if (directive.HasKey("map"))
        directive.GetString("map", targetMap, sizeof(targetMap));
    char name[MAX_MVM_MISSION_NAME_LENGTH];
    if (directive.HasKey("name"))
        directive.GetString("name", name, sizeof(name));

    g_iCustomMvMLastSeq = seq;
    g_iCustomMvMDownloadGen++;

    if (StrEqual(action, "restore"))
    {
        RestoreStockMvMMission(seq);
        return;
    }

    if (!StrEqual(action, "load") && !StrEqual(action, "replace"))
        return;

    if (g_cvReservationNumber.IntValue <= 0)
        return;

    if (!IsMannVsMachine() || GetMvMResource() == -1)
    {
        FailCustomMvMMission(seq, name, "", "Server is not currently running a Mann vs. Machine map.");
        return;
    }

    char realMap[MAX_MAP_NAME_LENGTH];
    GetCurrentMap(realMap, sizeof(realMap));
    if (!StrEqual(realMap, targetMap, false))
    {
        FailCustomMvMMission(seq, name, "", "Server map does not match the selected mission map.");
        return;
    }

    if (StrEqual(action, "load") && IsMvMWaveRunning())
    {
        FailCustomMvMMission(seq, name, "", "A wave is running. Press Load again on the reservation page to stop it.");
        return;
    }

    char revId[32];
    char sha256[65];
    if (!directive.HasKey("revision_id") || !directive.HasKey("sha256") || !directive.HasKey("size_bytes"))
    {
        FailCustomMvMMission(seq, name, "", "Incomplete mission directive from backend.");
        return;
    }
    directive.GetString("revision_id", revId, sizeof(revId));
    directive.GetString("sha256", sha256, sizeof(sha256));
    int expectedSize = directive.GetInt("size_bytes");

    if (!IsHexRevisionId(revId) || expectedSize <= 0 || expectedSize > MVM_MAX_POPFILE_BYTES || strlen(sha256) != 64)
    {
        FailCustomMvMMission(seq, name, revId, "Invalid revision metadata from backend.");
        return;
    }

    char backendURL[256];
    char apiKey[64];
    g_cvBackendURL.GetString(backendURL, sizeof(backendURL));
    g_cvAPIKey.GetString(apiKey, sizeof(apiKey));
    if (strlen(backendURL) == 0 || strlen(apiKey) == 0)
        return;

    EnsureMvMPopulationDir();
    char tmpPath[PLATFORM_MAX_PATH];
    Format(tmpPath, sizeof(tmpPath), "%s/.summon_tmp_%s.pop.part", MVM_POP_DIR, revId);
    DeleteFile(tmpPath);

    char url[512];
    Format(url, sizeof(url), "%s/internal/reservations/%d/mvm-mission/%s", backendURL, g_cvReservationNumber.IntValue, revId);

    DataPack pack = new DataPack();
    pack.WriteCell(g_iCustomMvMDownloadGen);
    pack.WriteCell(seq);
    pack.WriteCell(StrEqual(action, "replace") ? 1 : 0);
    pack.WriteCell(expectedSize);
    pack.WriteString(revId);
    pack.WriteString(name);
    pack.WriteString(realMap);
    pack.WriteString(sha256);
    pack.WriteString(tmpPath);

    HTTPRequest request = new HTTPRequest(url);
    request.SetHeader("X-API-Key", apiKey);
    request.Timeout = MVM_FETCH_TIMEOUT;
    request.DownloadFile(tmpPath, OnCustomMvMDownloaded, pack);
}

public void OnCustomMvMDownloaded(HTTPStatus status, DataPack pack, const char[] error)
{
    pack.Reset();
    int gen = pack.ReadCell();
    int seq = pack.ReadCell();
    bool isReplace = pack.ReadCell() != 0;
    int expectedSize = pack.ReadCell();
    char revId[32];
    char name[MAX_MVM_MISSION_NAME_LENGTH];
    char expectedMap[MAX_MAP_NAME_LENGTH];
    char expectedSha[65];
    char tmpPath[PLATFORM_MAX_PATH];
    pack.ReadString(revId, sizeof(revId));
    pack.ReadString(name, sizeof(name));
    pack.ReadString(expectedMap, sizeof(expectedMap));
    pack.ReadString(expectedSha, sizeof(expectedSha));
    pack.ReadString(tmpPath, sizeof(tmpPath));
    delete pack;

    if (gen != g_iCustomMvMDownloadGen)
    {
        DeleteFile(tmpPath);
        return;
    }

    if (strlen(error) > 0 || status != HTTPStatus_OK)
    {
        DeleteFile(tmpPath);
        FailCustomMvMMission(seq, name, revId, strlen(error) > 0 ? error : "Backend refused mission download.");
        return;
    }

    int actualSize = FileSize(tmpPath);
    if (actualSize != expectedSize || actualSize <= 0 || actualSize > MVM_MAX_POPFILE_BYTES)
    {
        DeleteFile(tmpPath);
        FailCustomMvMMission(seq, name, revId, "Downloaded mission size verification failed.");
        return;
    }

    char actualSha[65];
    if (!ComputeFileSHA256(tmpPath, actualSha, sizeof(actualSha)) || !StrEqual(actualSha, expectedSha, false))
    {
        DeleteFile(tmpPath);
        FailCustomMvMMission(seq, name, revId, "Downloaded mission SHA-256 digest mismatch.");
        return;
    }

    if (g_cvReservationNumber.IntValue <= 0 || !IsMannVsMachine() || GetMvMResource() == -1)
    {
        DeleteFile(tmpPath);
        return;
    }

    char realMap[MAX_MAP_NAME_LENGTH];
    GetCurrentMap(realMap, sizeof(realMap));
    if (!StrEqual(realMap, expectedMap, false))
    {
        DeleteFile(tmpPath);
        FailCustomMvMMission(seq, name, revId, "Map changed before the custom mission finished downloading.");
        return;
    }

    if (!isReplace && IsMvMWaveRunning())
    {
        DeleteFile(tmpPath);
        FailCustomMvMMission(seq, name, revId, "A wave started before the mission was downloaded. Press Load again on the reservation page to stop it.");
        return;
    }

    // Remove obsolete revisions so votes cannot pick them again.
    CleanupCustomMvMFilesExcept(tmpPath);

    char finalName[MAX_MAP_NAME_LENGTH + 32];
    Format(finalName, sizeof(finalName), "%s_summon_%s", realMap, revId);
    char finalPath[PLATFORM_MAX_PATH];
    Format(finalPath, sizeof(finalPath), "%s/%s.pop", MVM_POP_DIR, finalName);

    // RenameFile takes (destination, source).
    if (!RenameFile(finalPath, tmpPath))
    {
        DeleteFile(tmpPath);
        FailCustomMvMMission(seq, name, revId, "Could not atomically stage custom mission file.");
        return;
    }

    if (g_hCustomMvMWatchdogTimer != INVALID_HANDLE)
    {
        KillTimer(g_hCustomMvMWatchdogTimer);
        g_hCustomMvMWatchdogTimer = INVALID_HANDLE;
    }
    g_iCustomMvMRestoreSeq = -1;
    g_bCustomMvMActive = false;
    EngageCustomMvMGuard();
    strcopy(g_sCustomMvMRevision, sizeof(g_sCustomMvMRevision), revId);
    strcopy(g_sCustomMvMExpectedName, sizeof(g_sCustomMvMExpectedName), finalName);
    strcopy(g_sCustomMvMName, sizeof(g_sCustomMvMName), name);
    strcopy(g_sCustomMvMStatus, sizeof(g_sCustomMvMStatus), "selected");
    g_sCustomMvMError[0] = '\0';
    g_bCustomMvMLoadFailed = false;
    g_iCustomMvMAckSeq = seq;

    ServerCommand("tf_mvm_popfile \"%s\"", finalName);

    if (g_hCustomMvMVerifyTimer != INVALID_HANDLE)
        KillTimer(g_hCustomMvMVerifyTimer);
    g_hCustomMvMVerifyTimer = CreateTimer(1.5, Timer_VerifyCustomMvMLoad, gen, TIMER_FLAG_NO_MAPCHANGE);
}

void CleanupCustomMvMFilesExcept(const char[] keepPath)
{
    DirectoryListing dir = OpenDirectory(MVM_POP_DIR);
    if (dir == null)
        return;
    char entry[PLATFORM_MAX_PATH];
    char fullPath[PLATFORM_MAX_PATH];
    FileType type;
    while (dir.GetNext(entry, sizeof(entry), type))
    {
        if (type != FileType_File)
            continue;
        if (StrContains(entry, "_summon_", false) != -1
            || strncmp(entry, ".summon_tmp_", 12, false) == 0)
        {
            Format(fullPath, sizeof(fullPath), "%s/%s", MVM_POP_DIR, entry);
            if (!StrEqual(fullPath, keepPath, false))
                DeleteFile(fullPath);
        }
    }
    delete dir;
}

// TF2 starts the game once a player has picked both a team and a class. Until
// then it has not read the mission and reports no waves, stock missions
// included.
bool HasMvMGameStarted()
{
    return GameRules_GetRoundState() > RoundState_StartGame;
}

// TF2 titles a mission it does not know after its file name, which is an ID for
// uploaded missions. m_iszMvMPopfileName is only what players are sent, so the
// real name can go there. The game itself keeps the path elsewhere. Call this
// only while TF2 has the expected mission selected.
void ShowCustomMvMNameToPlayers()
{
    if (g_sCustomMvMName[0] == '\0')
        return;

    char current[PLATFORM_MAX_PATH];
    GetEntPropString(GetMvMResource(), Prop_Send, "m_iszMvMPopfileName", current, sizeof(current));
    if (StrEqual(current, g_sCustomMvMShownFile))
        return;

    // Titles leave out "mvm_" and ".pop". TF2 always sends a folder too, so
    // without one this cannot be mistaken for a mission TF2 has selected.
    Format(g_sCustomMvMShownFile, sizeof(g_sCustomMvMShownFile), "mvm_%s.pop", g_sCustomMvMName);
    strcopy(g_sCustomMvMShownMission, sizeof(g_sCustomMvMShownMission), g_sCustomMvMExpectedName);
    SetEntPropString(GetMvMResource(), Prop_Send, "m_iszMvMPopfileName", g_sCustomMvMShownFile);
}

public Action Timer_VerifyCustomMvMLoad(Handle timer, int gen)
{
    g_hCustomMvMVerifyTimer = INVALID_HANDLE;
    if (gen != g_iCustomMvMDownloadGen || !IsMannVsMachine() || GetMvMResource() == -1)
        return Plugin_Stop;

    char currentPop[MAX_MAP_NAME_LENGTH + 32];
    GetCurrentMvMMission(currentPop, sizeof(currentPop));
    int totalWaves = GetMvMWaveTotal();
    if (!StrEqual(currentPop, g_sCustomMvMExpectedName, false))
    {
        QuarantineAndRestoreStock("TF2 rejected or fell back from the custom mission file.");
        return Plugin_Stop;
    }
    ShowCustomMvMNameToPlayers();
    if (totalWaves <= 0)
    {
        if (HasMvMGameStarted())
        {
            QuarantineAndRestoreStock("TF2 loaded no waves from the custom mission file.");
            return Plugin_Stop;
        }
        // Before the game starts TF2 selects m_iszMvMPopfileName immediately
        // but leaves the wave count at 0. Stay "selected" with all guards
        // armed and confirm on the watchdog tick.
        strcopy(g_sCustomMvMStatus, sizeof(g_sCustomMvMStatus), "selected");
        if (g_hCustomMvMWatchdogTimer != INVALID_HANDLE)
            KillTimer(g_hCustomMvMWatchdogTimer);
        g_hCustomMvMWatchdogTimer = CreateTimer(1.0, Timer_CustomMvMWatchdog, _, TIMER_REPEAT | TIMER_FLAG_NO_MAPCHANGE);
        SendPlayerUpdate();
        return Plugin_Stop;
    }

    ActivateVerifiedCustomMvM(totalWaves);
    return Plugin_Stop;
}

void ActivateVerifiedCustomMvM(int totalWaves)
{
    g_bCustomMvMActive = true;
    strcopy(g_sCustomMvMStatus, sizeof(g_sCustomMvMStatus), "active");
    g_sCustomMvMError[0] = '\0';
    g_bCustomMvMLoadFailed = false;

    if (g_hCustomMvMWatchdogTimer == INVALID_HANDLE)
        g_hCustomMvMWatchdogTimer = CreateTimer(1.0, Timer_CustomMvMWatchdog, _, TIMER_REPEAT | TIMER_FLAG_NO_MAPCHANGE);

    char plural[2];
    strcopy(plural, sizeof(plural), totalWaves == 1 ? "" : "s");
    if (g_sCustomMvMName[0] != '\0')
        AnnounceMvM(0, "Loaded custom mission: %s (%d wave%s).", g_sCustomMvMName, totalWaves, plural);
    else
        AnnounceMvM(0, "Loaded custom mission (%d wave%s).", totalWaves, plural);
    SendPlayerUpdate();
}

// name is the mission that failed to load. An earlier one can still be playing,
// so this must not report a quarantine, which makes the backend restore the
// stock mission. Only missions that TF2 could not run are quarantined.
void FailCustomMvMMission(int seq, const char[] name, const char[] revId, const char[] reason)
{
    g_iCustomMvMAckSeq = seq;
    g_bCustomMvMLoadFailed = true;
    strcopy(g_sCustomMvMFailedRevision, sizeof(g_sCustomMvMFailedRevision), revId);
    strcopy(g_sCustomMvMFailedError, sizeof(g_sCustomMvMFailedError), reason);
    if (name[0] != '\0')
        AnnounceMvM(0, "Custom mission error (%s): %s", name, reason);
    else
        AnnounceMvM(0, "Custom mission error: %s", reason);
    SendPlayerUpdate();
}

void QuarantineAndRestoreStock(const char[] reason)
{
    strcopy(g_sCustomMvMStatus, sizeof(g_sCustomMvMStatus), "quarantined");
    strcopy(g_sCustomMvMError, sizeof(g_sCustomMvMError), reason);
    g_bCustomMvMLoadFailed = false;
    if (g_sCustomMvMName[0] != '\0')
        AnnounceMvM(0, "Custom mission quarantined: %s (%s). Restoring stock mission.", g_sCustomMvMName, reason);
    else
        AnnounceMvM(0, "Custom mission quarantined (%s). Restoring stock mission.", reason);
    LogError("[summon] Custom MvM mission %s quarantined: %s", g_sCustomMvMRevision, reason);
    RestoreStockMvMMission(0);
    SendPlayerUpdate();
}

void RestoreStockMvMMission(int seq)
{
    g_bCustomMvMActive = false;
    g_iCustomMvMRestoreSeq = seq;
    g_iCustomMvMRestoreRestarts = 0;
    if (g_hCustomMvMVerifyTimer != INVALID_HANDLE)
    {
        KillTimer(g_hCustomMvMVerifyTimer);
        g_hCustomMvMVerifyTimer = INVALID_HANDLE;
    }
    CleanupCustomMvMFiles();
    if (!IsMannVsMachine())
    {
        ResetCustomMvMState(seq == 0);
        SendPlayerUpdate();
        return;
    }

    // ServerCommand is queued. Keep the guard until the resource reports
    // a stock popfile, including when recovery started inside the watchdog.
    char realMap[MAX_MAP_NAME_LENGTH];
    GetCurrentMap(realMap, sizeof(realMap));
    char currentPop[MAX_MAP_NAME_LENGTH + 32];
    if (GetMvMResource() != -1)
        GetCurrentMvMMission(currentPop, sizeof(currentPop));
    if (!StrEqual(currentPop, realMap, false))
        ServerCommand("tf_mvm_popfile \"%s\"", realMap);
    if (g_hCustomMvMWatchdogTimer == INVALID_HANDLE)
        g_hCustomMvMWatchdogTimer = CreateTimer(1.0, Timer_CustomMvMWatchdog, _, TIMER_REPEAT | TIMER_FLAG_NO_MAPCHANGE);
}

// After a mission whose first wave TF2 cannot parse, it has no waves at all and
// does not read the next mission until a round restart. Between waves a restart
// only starts the round, so it can take a second one.
bool RestartForStockMvMWaves()
{
    if (!HasMvMGameStarted() || GetMvMWaveTotal() > 0
        || g_iCustomMvMRestoreRestarts >= MVM_MAX_RESTORE_RESTARTS)
        return false;

    g_iCustomMvMRestoreRestarts++;
    ServerCommand("mp_restartgame_immediate 1");
    return true;
}

public Action Timer_CustomMvMWatchdog(Handle timer)
{
    if (!IsMannVsMachine() || GetMvMResource() == -1)
        return Plugin_Continue;

    char currentPop[MAX_MAP_NAME_LENGTH + 32];
    GetCurrentMvMMission(currentPop, sizeof(currentPop));
    if (currentPop[0] == '\0')
        return Plugin_Continue;

    // Votes and sm_mission can change the popfile without changing the map.
    // Preserve the players' choice and retire the staged file and its guard.
    if (StrContains(currentPop, "_summon_", false) == -1)
    {
        if (g_iCustomMvMRestoreSeq >= 0 && RestartForStockMvMWaves())
            return Plugin_Continue;
        g_hCustomMvMWatchdogTimer = INVALID_HANDLE;
        if (g_iCustomMvMRestoreSeq < 0)
            CleanupCustomMvMFiles();
        else
            AnnounceMvM(0, "Restored stock mission.");
        ResetCustomMvMState(g_iCustomMvMRestoreSeq == 0);
        SendPlayerUpdate();
        return Plugin_Stop;
    }
    if (g_iCustomMvMRestoreSeq >= 0)
        return Plugin_Continue;
    if (!StrEqual(currentPop, g_sCustomMvMExpectedName, false))
    {
        QuarantineAndRestoreStock("TF2 switched to an unexpected custom mission file.");
        return Plugin_Continue;
    }
    ShowCustomMvMNameToPlayers();

    // The wave count means nothing until the game has started.
    if (!g_bCustomMvMActive && g_sCustomMvMRevision[0] != '\0' && StrEqual(g_sCustomMvMStatus, "selected"))
    {
        int totalWaves = GetMvMWaveTotal();
        if (totalWaves > 0)
        {
            ActivateVerifiedCustomMvM(totalWaves);
        }
        else if (HasMvMGameStarted())
        {
            QuarantineAndRestoreStock("TF2 loaded no waves from the custom mission file.");
        }
        return Plugin_Continue;
    }
    if (!g_bCustomMvMActive)
    {
        g_hCustomMvMWatchdogTimer = INVALID_HANDLE;
        return Plugin_Stop;
    }

    if (g_cvPointServerCommand != null)
    {
        char cur[32];
        g_cvPointServerCommand.GetString(cur, sizeof(cur));
        if (!StrEqual(cur, POINT_SERVERCOMMAND_DISALLOW, false))
            g_cvPointServerCommand.SetString(POINT_SERVERCOMMAND_DISALLOW);
    }
    if (g_cvCheats != null && g_cvCheats.BoolValue)
        g_cvCheats.SetInt(0);
    if (g_cvMvMMaxInvaders != null && g_cvMvMMaxInvaders.IntValue != MVM_MAX_INVADERS)
        g_cvMvMMaxInvaders.SetInt(MVM_MAX_INVADERS);

    if (GetEntityCount() >= MVM_MAX_ENTITIES)
    {
        QuarantineAndRestoreStock("Server entity limit exceeded.");
    }

    return Plugin_Continue;
}

// Pure SourcePawn SHA-256 over a file (FIPS 180-4) with tiny stack usage.
int SHA256_ROTR(int x, int n)
{
    return (x >>> n) | (x << (32 - n));
}

void SHA256_Transform(int state[8], const int block[64])
{
    static const int k[64] = {
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
        0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
        0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
        0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
        0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
        0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
        0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2
    };

    int w[64];
    for (int i = 0; i < 16; i++)
    {
        int j = i * 4;
        w[i] = ((block[j] & 0xFF) << 24)
            | ((block[j + 1] & 0xFF) << 16)
            | ((block[j + 2] & 0xFF) << 8)
            | (block[j + 3] & 0xFF);
    }
    for (int i = 16; i < 64; i++)
    {
        int s0 = SHA256_ROTR(w[i - 15], 7) ^ SHA256_ROTR(w[i - 15], 18) ^ (w[i - 15] >>> 3);
        int s1 = SHA256_ROTR(w[i - 2], 17) ^ SHA256_ROTR(w[i - 2], 19) ^ (w[i - 2] >>> 10);
        w[i] = w[i - 16] + s0 + w[i - 7] + s1;
    }

    int a = state[0];
    int b = state[1];
    int c = state[2];
    int d = state[3];
    int e = state[4];
    int f = state[5];
    int g = state[6];
    int h = state[7];

    for (int i = 0; i < 64; i++)
    {
        int S1 = SHA256_ROTR(e, 6) ^ SHA256_ROTR(e, 11) ^ SHA256_ROTR(e, 25);
        int ch = (e & f) ^ ((~e) & g);
        int temp1 = h + S1 + ch + k[i] + w[i];
        int S0 = SHA256_ROTR(a, 2) ^ SHA256_ROTR(a, 13) ^ SHA256_ROTR(a, 22);
        int maj = (a & b) ^ (a & c) ^ (b & c);
        int temp2 = S0 + maj;

        h = g;
        g = f;
        f = e;
        e = d + temp1;
        d = c;
        c = b;
        b = a;
        a = temp1 + temp2;
    }

    state[0] += a;
    state[1] += b;
    state[2] += c;
    state[3] += d;
    state[4] += e;
    state[5] += f;
    state[6] += g;
    state[7] += h;
}

bool ComputeFileSHA256(const char[] path, char[] hexOut, int hexSize)
{
    if (hexSize < 65)
        return false;

    File file = OpenFile(path, "rb");
    if (file == null)
        return false;

    int state[8] = {
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
        0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19
    };
    int block[64];
    int chunk[64];
    int blockLen = 0;
    int totalBytes = 0;

    while (!file.EndOfFile())
    {
        int read = file.Read(chunk, sizeof(chunk), 1);
        if (read <= 0)
            break;
        totalBytes += read;
        for (int i = 0; i < read; i++)
        {
            block[blockLen++] = chunk[i] & 0xFF;
            if (blockLen == 64)
            {
                SHA256_Transform(state, block);
                blockLen = 0;
            }
        }
    }
    delete file;

    block[blockLen++] = 0x80;
    if (blockLen > 56)
    {
        while (blockLen < 64)
            block[blockLen++] = 0;
        SHA256_Transform(state, block);
        blockLen = 0;
    }
    while (blockLen < 56)
        block[blockLen++] = 0;

    // File size is capped at 1 MiB, so bit length fits safely in 32 bits.
    int bitLen = totalBytes * 8;
    block[56] = 0;
    block[57] = 0;
    block[58] = 0;
    block[59] = 0;
    block[60] = (bitLen >>> 24) & 0xFF;
    block[61] = (bitLen >>> 16) & 0xFF;
    block[62] = (bitLen >>> 8) & 0xFF;
    block[63] = bitLen & 0xFF;
    SHA256_Transform(state, block);

    Format(
        hexOut, hexSize,
        "%08x%08x%08x%08x%08x%08x%08x%08x",
        state[0], state[1], state[2], state[3],
        state[4], state[5], state[6], state[7]
    );
    return true;
}

// ============================================================================
// Restart
// ============================================================================

public Action Command_Restart(int client, int args)
{
    if (client == 0)
        return Plugin_Continue;

    if (!IsOwner(client))
    {
        PrintToChat(client, "\x01[\x07FF6600Summon\x01] \x07FF6666Only the reservation owner can restart.");
        return Plugin_Handled;
    }

    ShowRestartMenu(client);
    return Plugin_Handled;
}

void ShowRestartMenu(int client)
{
    Menu menu = new Menu(RestartMenuHandler);
    menu.SetTitle("Restart Options");
    menu.ExitBackButton = true;
    menu.AddItem("tournament", "Restart Tournament");
    menu.AddItem("game", "Restart Game");
    menu.AddItem("round", "Restart Round");
    menu.Display(client, 30);
}

public int RestartMenuHandler(Menu menu, MenuAction action, int param1, int param2)
{
    if (action == MenuAction_Select)
    {
        if (!IsOwner(param1))
        {
            PrintToChat(param1, "\x01[\x07FF6600Summon\x01] \x07FF6666Only the active reservation owner can restart.");
            return 0;
        }

        char info[32];
        menu.GetItem(param2, info, sizeof(info));

        if (StrEqual(info, "tournament"))
        {
            ServerCommand("mp_tournament_restart");
            PrintToChatAll("\x01[\x07FF6600Summon\x01] \x0799FF99Tournament restarted.");
        }
        else if (StrEqual(info, "game"))
        {
            ServerCommand("mp_restartgame 5");
            PrintToChatAll("\x01[\x07FF6600Summon\x01] \x0799FF99Game restarting in 5 seconds...");
        }
        else if (StrEqual(info, "round"))
        {
            ServerCommand("mp_restartround 5");
            PrintToChatAll("\x01[\x07FF6600Summon\x01] \x0799FF99Round restarting in 5 seconds...");
        }
    }
    else if (action == MenuAction_Cancel && param2 == MenuCancel_ExitBack)
    {
        if (IsOwner(param1))
            ShowOwnerAdminMenu(param1);
    }
    else if (action == MenuAction_End)
    {
        delete menu;
    }
    return 0;
}

// ============================================================================
// Competitive Config
// ============================================================================

// Allowed config prefixes -- any cfg file starting with one of these is valid.
// Each prefix is paired with the league whose menu lists its configs. The names
// match the web panel's. AsiaFortress names its 6s configs afc_* and its
// Highlander configs af_*, so both share one league. The MGE and KOTF configs
// have no league prefix, so their entries are whole config names.
static const char g_sConfigPrefixes[][][] = {
    { "rgl_", "RGL" },
    { "etf2l_", "ETF2L" },
    { "fbtf_", "FBTF" },
    { "tfarena_", "TFArena" },
    { "ultitrio_", "Ultitrio" },
    { "ozfortress_", "ozfortress" },
    { "cltf2_", "CLTF2" },
    { "afc_", "AsiaFortress" },
    { "af_", "AsiaFortress" },
    { "1v1mge", "MGE" },
    { "2v2mge", "MGE" },
    { "mge_unrestricted", "MGE" },
    { "kotf", "KOTF" }
};

// Main leagues are listed first in the config menu; the rest follow
// alphabetically. Keep in sync with LEAGUE_PRIORITY in
// app/services/competitive_configs.py.
static const char g_sLeaguePriority[][] = {
    "ETF2L",
    "RGL",
    "ozfortress",
    "AsiaFortress",
    "FBTF"
};

// RGL plugins to move between disabled/ and plugins/ when RGL configs are loaded.
// Excludes p4sstime and roundtimer_override (rglupdater manages roundtimer_override itself).
static const char g_sRGLPlugins[][] = {
    "config_checker.smx",
    "rglqol.smx",
    "updater.smx",
    "demo_check_no_discord.smx",
    "rglupdater.smx"
};

// RGL plugins that RGL configs load from disabled/ themselves. They stay
// loaded across map changes, so unload them with the RGL plugins.
// roundtimer_override would keep shortening the round timer under another
// league's config.
static const char g_sRGLConfigPlugins[][] = {
    "disabled/p4sstime.smx",
    "disabled/roundtimer_override.smx"
};

// SOAP DM plugins to move between disabled/ and plugins/ when competitive
// configs are loaded. soap_tournament reloads soap_tf2dm on every map start
// and unloads it only once both teams ready up in tournament mode. Without
// tournament mode it would never unload, and the map would keep its
// objectives locked and its resupply cabinets removed.
static const char g_sSOAPPlugins[][] = {
    "soap_tf2dm.smx",
    "soap_tournament.smx"
};

// soap_tf2dm settings whose change handlers open the doors and remove the
// resupply cabinets and spawn rooms. Loaded mid-round, soap_tf2dm does both
// before it reads these settings, so it skips them until the next round
// start.
static const char g_sSOAPMapConVars[][] = {
    "soap_opendoors",
    "soap_disablecabinet"
};

enum PluginMove
{
    PluginMove_Failed,
    PluginMove_InPlace,
    PluginMove_Moved
};

// Moves a plugin file into plugins/ or into plugins/disabled/. SourceMod loads
// every plugin in plugins/ again on map change, so a plugin that is only
// unloaded comes back on the next map.
PluginMove MovePlugin(const char[] plugin, bool enable)
{
    char enabledPath[PLATFORM_MAX_PATH];
    char disabledPath[PLATFORM_MAX_PATH];
    BuildPath(Path_SM, enabledPath, sizeof(enabledPath), "plugins/%s", plugin);
    BuildPath(Path_SM, disabledPath, sizeof(disabledPath), "plugins/disabled/%s", plugin);

    if (FileExists(enabledPath))
    {
        // Keep the copy in plugins/ (e.g., re-downloaded by RGL Updater).
        // Remove any copy in disabled/, which is stale and would block the
        // rename.
        if (FileExists(disabledPath))
            DeleteFile(disabledPath);

        if (enable)
            return PluginMove_InPlace;

        if (!RenameFile(disabledPath, enabledPath))
        {
            LogError("[summon] Failed to move plugin to disabled/: %s", plugin);
            return PluginMove_Failed;
        }

        LogMessage("[summon] Moved plugin to disabled/: %s", plugin);
        return PluginMove_Moved;
    }

    if (!FileExists(disabledPath))
    {
        LogError("[summon] Plugin not found in either location: %s", plugin);
        return PluginMove_Failed;
    }

    if (!enable)
        return PluginMove_InPlace;

    if (!RenameFile(enabledPath, disabledPath))
    {
        LogError("[summon] Failed to move plugin to plugins/: %s", plugin);
        return PluginMove_Failed;
    }

    LogMessage("[summon] Moved plugin to plugins/: %s", plugin);
    return PluginMove_Moved;
}

void EnableRGLPlugins()
{
    for (int i = 0; i < sizeof(g_sRGLPlugins); i++)
    {
        if (MovePlugin(g_sRGLPlugins[i], true) != PluginMove_Failed)
            ServerCommand("sm plugins load %s", g_sRGLPlugins[i]);
    }
}

void DisableRGLPlugins()
{
    // Unload all RGL plugins first to stop the Updater from re-downloading
    // files while we move them.
    for (int i = sizeof(g_sRGLPlugins) - 1; i >= 0; i--)
    {
        if (FindPluginByFile(g_sRGLPlugins[i]) != null)
            ServerCommand("sm plugins unload %s", g_sRGLPlugins[i]);
    }
    for (int i = 0; i < sizeof(g_sRGLConfigPlugins); i++)
    {
        if (FindPluginByFile(g_sRGLConfigPlugins[i]) != null)
            ServerCommand("sm plugins unload %s", g_sRGLConfigPlugins[i]);
    }
    ServerExecute();

    for (int i = 0; i < sizeof(g_sRGLPlugins); i++)
    {
        MovePlugin(g_sRGLPlugins[i], false);
    }

    // RGL configs turn the engine's map-change protection on, and a config
    // that does not set it would leave it on. Run from RCON, the unloads
    // above may not have happened yet, so the change hook could still find
    // rglqol loaded.
    DisableTVDelayMapChangeProtect();
}

void EnableSOAPPlugins()
{
    // Once enabled, SOAP is run by soap_tournament, which unloads soap_tf2dm
    // for a live match. Loading soap_tf2dm again for another config would
    // start a deathmatch mid-match, so load only what was in disabled/.
    bool loaded = false;
    for (int i = 0; i < sizeof(g_sSOAPPlugins); i++)
    {
        if (MovePlugin(g_sSOAPPlugins[i], true) == PluginMove_Moved)
        {
            ServerCommand("sm plugins load %s", g_sSOAPPlugins[i]);
            loaded = true;
        }
    }

    // Wait for the queued loads and the config to run first.
    if (loaded)
        CreateTimer(1.0, Timer_ApplySOAPMapSettings, _, TIMER_FLAG_NO_MAPCHANGE);
}

// Changes each enabled SOAP map setting and changes it back, so soap_tf2dm
// opens the doors and removes the resupply cabinets and spawn rooms now
// instead of at the next round start.
public Action Timer_ApplySOAPMapSettings(Handle timer)
{
    for (int i = 0; i < sizeof(g_sSOAPMapConVars); i++)
    {
        // Leave a disabled setting alone: turning one off makes soap_tf2dm
        // restart the game, which in tournament mode ends the ready-up period.
        ConVar cvar = FindConVar(g_sSOAPMapConVars[i]);
        if (cvar == null || cvar.IntValue < 1)
            continue;

        // Skip the chat notice for these temporary values.
        int flags = cvar.Flags;
        int value = cvar.IntValue;
        cvar.Flags = flags & ~FCVAR_NOTIFY;
        cvar.IntValue = value + 1;
        cvar.IntValue = value;
        cvar.Flags = flags;
    }
    return Plugin_Stop;
}

// Returns true if any SOAP plugin was moved to disabled/.
bool DisableSOAPPlugins()
{
    for (int i = sizeof(g_sSOAPPlugins) - 1; i >= 0; i--)
    {
        ServerCommand("sm plugins unload %s", g_sSOAPPlugins[i]);
    }
    ServerExecute();

    bool moved = false;
    for (int i = 0; i < sizeof(g_sSOAPPlugins); i++)
    {
        if (MovePlugin(g_sSOAPPlugins[i], false) == PluginMove_Moved)
            moved = true;
    }
    return moved;
}

bool IsMGEConfig(const char[] cfgFile)
{
    for (int i = 0; i < sizeof(g_sConfigPrefixes); i++)
    {
        if (StrEqual(g_sConfigPrefixes[i][1], "MGE") &&
            strncmp(cfgFile, g_sConfigPrefixes[i][0], strlen(g_sConfigPrefixes[i][0]), false) == 0)
            return true;
    }
    return false;
}

// A server starts without bots. The reset config's tf_bot_quota 0 only removes
// the bots that count toward the quota, and bot_kick needs sv_cheats. In Mann
// vs. Machine the game connects the robots itself and keeps the idle ones in
// spectator. Kicked, they do not come back until the map loads again, so only
// bots on RED, the players' team, are removed there.
void KickBots()
{
    bool mannVsMachine = IsMannVsMachine();
    for (int i = 1; i <= MaxClients; i++)
    {
        if (!IsClientConnected(i) || !IsFakeClient(i) || IsClientSourceTV(i) || IsClientReplay(i))
            continue;
        if (mannVsMachine && (!IsClientInGame(i) || GetClientTeam(i) != TF_TEAM_RED))
            continue;

        KickClient(i, "Removed by summon_reset");
    }
}

void ExecuteConfig(const char[] cfgFile)
{
    bool restartGame = false;

    if (g_bAutoConfig && !g_bAutoExecuting)
    {
        g_bAutoConfig = false;
        PrintToChatAll("\x01[\x07FF6600Summon\x01] Auto config is off. Use \x0799FF99!config auto\x01 to turn it back on.");
    }

    if (StrEqual(cfgFile, "summon_reset", false))
    {
        DisableRGLPlugins();
        // SOAP does not undo its changes when unloaded: the objectives stay
        // locked and the resupply cabinets and spawn rooms stay removed.
        // Restarting the game recreates the map's entities. An empty server
        // waiting in pregame recreates them anyway once players join, and a
        // restart there would wait for the players and then end the ready-up
        // period of a competitive config loaded in the meantime.
        bool soapDisabled = DisableSOAPPlugins();
        restartGame = soapDisabled && GameRules_GetRoundState() != RoundState_Pregame;
        KickBots();
    }
    else
    {
        // The RGL plugins keep acting on later configs: rglqol blocks
        // changelevel after a match and forces a map change when tv_enable
        // or sv_pure changes. Remove them for other leagues' configs.
        if (strncmp(cfgFile, "rgl_", 4, false) == 0)
        {
            EnableRGLPlugins();
        }
        else
        {
            DisableRGLPlugins();
        }
        if (IsMGEConfig(cfgFile))
        {
            // soap_tf2dm refuses to load on MGE maps, so SOAP would only
            // leave soap_tournament loading it again on every tournament
            // restart. Once both teams ready up, soap_tournament also
            // unloads SourceMod's vote and chat trigger plugins. No restart:
            // on an MGE map soap_tf2dm changed nothing, and in tournament
            // mode a restart would end the ready-up period.
            DisableSOAPPlugins();
        }
        else
        {
            // No restart here: in tournament mode it would end the ready-up
            // period. EnableSOAPPlugins applies SOAP's map changes instead.
            EnableSOAPPlugins();
        }
    }

    // The engine runs servercfgfile after every map change. Some configs,
    // such as RGL's and the MGE ones, set it to their own name to run again;
    // the others leave it alone. Without this reset, the next map would run
    // the last such config over a later one that does not set it. Queued, so
    // it stays in order with a config still waiting to run.
    ServerCommand("servercfgfile server.cfg");
    ServerCommand("exec %s", cfgFile);

    if (restartGame)
        ServerCommand("mp_restartgame_immediate 1");

    if (StrEqual(cfgFile, "summon_reset", false))
        strcopy(g_sCurrentConfig, sizeof(g_sCurrentConfig), "none");
    else
        strcopy(g_sCurrentConfig, sizeof(g_sCurrentConfig), cfgFile);

    g_bConfigMismatchChecked = false;
    g_bConfigMismatchReadyChecked = false;
    ScheduleConfigMismatchCheck(CONFIG_MISMATCH_LOAD_DELAY);

    SendPlayerUpdate();
}

void PrintCurrentConfig(int client)
{
    if (g_bAutoConfig)
        PrintToChat(client, "\x01[\x07FF6600Summon\x01] Current config: \x07FFFF00%s\x01 (Auto)", g_sCurrentConfig);
    else
        PrintToChat(client, "\x01[\x07FF6600Summon\x01] Current config: \x07FFFF00%s", g_sCurrentConfig);
}

bool IsAllowedConfig(const char[] cfgFile)
{
    if (StrEqual(cfgFile, "summon_reset", false))
    {
        return FileExists("cfg/summon_reset.cfg");
    }
    for (int i = 0; i < sizeof(g_sConfigPrefixes); i++)
    {
        if (strncmp(cfgFile, g_sConfigPrefixes[i][0], strlen(g_sConfigPrefixes[i][0]), false) == 0)
        {
            char path[PLATFORM_MAX_PATH];
            Format(path, sizeof(path), "cfg/%s.cfg", cfgFile);
            return FileExists(path);
        }
    }
    return false;
}

// Gets the league of a cfg/ file name for the config menus. Returns false if
// the file is not a selectable config.
bool GetConfigFileLeague(const char[] filename, char[] league, int leagueSize)
{
    int len = strlen(filename);
    if (len < 5 || strcmp(filename[len - 4], ".cfg") != 0)
        return false;

    // Skip base/internal configs
    if ((len >= 9 && strcmp(filename[len - 9], "_base.cfg") == 0) ||
        (len >= 11 && strcmp(filename[len - 11], "_custom.cfg") == 0) ||
        (len >= 12 && strcmp(filename[len - 12], "_common.cfg") == 0))
        return false;

    for (int i = 0; i < sizeof(g_sConfigPrefixes); i++)
    {
        if (strncmp(filename, g_sConfigPrefixes[i][0], strlen(g_sConfigPrefixes[i][0]), false) == 0)
        {
            strcopy(league, leagueSize, g_sConfigPrefixes[i][1]);
            return true;
        }
    }
    return false;
}

public Action Command_Config(int client, int args)
{
    if (client == 0)
    {
        // Server console: execute directly if valid
        if (args < 1)
        {
            PrintToServer("[summon] Usage: sm_config <config_name>");
            return Plugin_Handled;
        }
        char cfgFile[64];
        GetCmdArg(1, cfgFile, sizeof(cfgFile));
        if (IsAutoConfigArgument(cfgFile))
        {
            if (EnableAutoConfig(cfgFile))
                PrintToServer("[summon] Auto config on (%s): %s", g_sAutoLeague, g_sCurrentConfig);
            else
                PrintToServer("[summon] Auto config needs a league: sm_config auto_<league>");
        }
        else if (IsAllowedConfig(cfgFile))
        {
            ExecuteConfig(cfgFile);
            PrintToServer("[summon] Loaded config: %s", cfgFile);
            PrintToChatAll("\x01[\x07FF6600Summon\x01] \x0799FF99Loaded config: \x07FFFF00%s", cfgFile);
        }
        else
        {
            PrintToServer("[summon] Unknown config: %s", cfgFile);
            PrintToChatAll("\x01[\x07FF6600Summon\x01] \x07FF6666Config not found: \x07FFFF00%s", cfgFile);
        }
        return Plugin_Handled;
    }

    if (!IsOwner(client))
    {
        PrintCurrentConfig(client);
        PrintToChat(client, "\x01[\x07FF6600Summon\x01] \x07FF6666Only the reservation owner can load configs.");
        return Plugin_Handled;
    }

    if (args < 1)
    {
        // No argument -- show the current config and the league menu
        PrintCurrentConfig(client);
        ShowLeagueMenu(client);
        return Plugin_Handled;
    }

    char cfgFile[64];
    GetCmdArg(1, cfgFile, sizeof(cfgFile));

    // Owners turn Auto on with the region's league only.
    if (StrEqual(cfgFile, "auto", false))
    {
        if (!EnableAutoConfig(cfgFile))
            PrintToChat(client, "\x01[\x07FF6600Summon\x01] \x07FF6666Auto config is not available on this server yet.");
        return Plugin_Handled;
    }

    if (!IsAllowedConfig(cfgFile))
    {
        PrintToChat(client, "\x01[\x07FF6600Summon\x01] \x07FF6666Unknown config. Use \x0799FF99!config\x01 to see available options.");
        return Plugin_Handled;
    }

    ExecuteConfig(cfgFile);
    PrintToChatAll("\x01[\x07FF6600Summon\x01] \x0799FF99Loaded config: \x07FFFF00%s", cfgFile);

    return Plugin_Handled;
}

void ShowLeagueMenu(int client)
{
    Menu menu = new Menu(LeagueMenuHandler);
    menu.SetTitle("Select League\nCurrent: %s", g_sCurrentConfig);
    menu.ExitBackButton = true;

    // Scan cfg/ directory and collect leagues that have at least one config file
    ArrayList leagues = new ArrayList(ByteCountToCells(32));

    DirectoryListing dir = OpenDirectory("cfg");
    if (dir != null)
    {
        char filename[PLATFORM_MAX_PATH];
        char league[32];
        FileType type;
        while (dir.GetNext(filename, sizeof(filename), type))
        {
            if (type != FileType_File)
                continue;

            // Add if not already in the list
            if (GetConfigFileLeague(filename, league, sizeof(league)) && leagues.FindString(league) == -1)
            {
                leagues.PushString(league);
            }
        }
        delete dir;
    }

    leagues.SortCustom(SortLeagueStrings);

    // Listed first so they stay on the first page as leagues are added
    menu.AddItem("summon_reset", "Reset to Defaults");
    char autoLabel[64];
    char leagueName[32];
    if (GetAutoConfigLeagueName(leagueName, sizeof(leagueName)))
    {
        Format(autoLabel, sizeof(autoLabel), "Auto (%s)%s", leagueName, g_bAutoConfig ? " - on" : "");
        menu.AddItem("auto", autoLabel);
    }

    for (int i = 0; i < leagues.Length; i++)
    {
        char league[32];
        leagues.GetString(i, league, sizeof(league));
        menu.AddItem(league, league);
    }

    delete leagues;

    menu.Display(client, 30);
}

public int SortLeagueStrings(int index1, int index2, Handle array, Handle hndl)
{
    ArrayList list = view_as<ArrayList>(array);
    char str1[32], str2[32];
    list.GetString(index1, str1, sizeof(str1));
    list.GetString(index2, str2, sizeof(str2));

    int priority1 = GetLeaguePriority(str1);
    int priority2 = GetLeaguePriority(str2);
    if (priority1 != priority2)
        return priority1 - priority2;
    return strcmp(str1, str2, false);
}

int GetLeaguePriority(const char[] league)
{
    for (int i = 0; i < sizeof(g_sLeaguePriority); i++)
    {
        if (StrEqual(league, g_sLeaguePriority[i]))
            return i;
    }
    return sizeof(g_sLeaguePriority);
}

public int LeagueMenuHandler(Menu menu, MenuAction action, int param1, int param2)
{
    if (action == MenuAction_Select)
    {
        if (!IsOwner(param1))
        {
            PrintToChat(param1, "\x01[\x07FF6600Summon\x01] \x07FF6666Only the active reservation owner can load configs.");
            return 0;
        }

        char info[32];
        menu.GetItem(param2, info, sizeof(info));

        if (StrEqual(info, "summon_reset"))
        {
            ExecuteConfig("summon_reset");
            PrintToChatAll("\x01[\x07FF6600Summon\x01] \x0799FF99Config reset to Valve defaults.");
        }
        else if (StrEqual(info, "auto"))
        {
            if (!EnableAutoConfig(info))
                PrintToChat(param1, "\x01[\x07FF6600Summon\x01] \x07FF6666Auto config is not available on this server yet.");
        }
        else
        {
            ShowConfigMenu(param1, info);
        }
    }
    else if (action == MenuAction_Cancel && param2 == MenuCancel_ExitBack)
    {
        if (IsOwner(param1))
            ShowOwnerAdminMenu(param1);
    }
    else if (action == MenuAction_End)
    {
        delete menu;
    }
    return 0;
}

void ShowConfigMenu(int client, const char[] league)
{
    Menu menu = new Menu(ConfigMenuHandler);
    menu.SetTitle("Select Config");
    menu.ExitBackButton = true;

    // Scan cfg/ directory for the league's .cfg files
    DirectoryListing dir = OpenDirectory("cfg");
    if (dir == null)
    {
        PrintToChat(client, "\x01[\x07FF6600Summon\x01] \x07FF6666Could not read cfg directory.");
        delete menu;
        return;
    }

    ArrayList configs = new ArrayList(ByteCountToCells(64));

    char filename[PLATFORM_MAX_PATH];
    char fileLeague[32];
    FileType type;
    while (dir.GetNext(filename, sizeof(filename), type))
    {
        if (type != FileType_File)
            continue;

        if (!GetConfigFileLeague(filename, fileLeague, sizeof(fileLeague)) || !StrEqual(fileLeague, league))
            continue;

        // Strip .cfg extension for the menu item
        int len = strlen(filename);
        char cfgName[64];
        strcopy(cfgName, sizeof(cfgName), filename);
        cfgName[len - 4] = '\0';

        configs.PushString(cfgName);
    }

    delete dir;

    // The directory order depends on the host filesystem (ext4 returns hash
    // order), so sort to match the web panel.
    configs.Sort(Sort_Ascending, Sort_String);

    for (int i = 0; i < configs.Length; i++)
    {
        char cfgName[64];
        configs.GetString(i, cfgName, sizeof(cfgName));
        menu.AddItem(cfgName, cfgName);
    }

    delete configs;
    menu.Display(client, 30);
}

public int ConfigMenuHandler(Menu menu, MenuAction action, int param1, int param2)
{
    if (action == MenuAction_Select)
    {
        if (!IsOwner(param1))
        {
            PrintToChat(param1, "\x01[\x07FF6600Summon\x01] \x07FF6666Only the active reservation owner can load configs.");
            return 0;
        }

        char cfgFile[64];
        menu.GetItem(param2, cfgFile, sizeof(cfgFile));

        if (IsAllowedConfig(cfgFile))
        {
            ExecuteConfig(cfgFile);
            PrintToChatAll("\x01[\x07FF6600Summon\x01] \x0799FF99Loaded config: \x07FFFF00%s", cfgFile);
        }
    }
    else if (action == MenuAction_Cancel && param2 == MenuCancel_ExitBack)
    {
        if (IsOwner(param1))
            ShowLeagueMenu(param1);
    }
    else if (action == MenuAction_End)
    {
        delete menu;
    }
    return 0;
}

// ============================================================================
// Config Mismatch Warning
// ============================================================================

// A league config is written for one game mode, and it stays loaded when the
// map changes, so a KOTH map can end up with a 5CP config. When the map's
// mode and the config's differ, everyone is told in chat, at most twice per
// map and config: once after players join or the config loads, and once when
// a team first readies up. Nothing is changed, since the owner may want it.

enum ConfigMode
{
    ConfigMode_Unknown,
    ConfigMode_CP,          // symmetric control points: 5CP and 3CP
    ConfigMode_KOTH,
    ConfigMode_Stopwatch,   // Attack/Defend and Payload
    ConfigMode_PayloadRace,
    ConfigMode_CTF
};

// Game modes as config names spell them, between underscores.
static const char g_sConfigModeTokens[][] = {
    "5cp",
    "3cp",
    "koth",
    "stopwatch",
    "plr",
    "ctf"
};

static const ConfigMode g_iConfigModeTokenModes[] = {
    ConfigMode_CP,
    ConfigMode_CP,
    ConfigMode_KOTH,
    ConfigMode_Stopwatch,
    ConfigMode_PayloadRace,
    ConfigMode_CTF
};

// Maps for formats with their own configs. They run on KOTH or CTF logic, so
// the game rules alone would report them as those modes. BBall maps are named
// ctf_bball_* or ctf_ballin_*.
static const char g_sOwnFormatMapNames[][] = {
    "bball",
    "ballin",
    "ultiduo",
    "ultitrio",
    "kotf"
};

// Finds the game mode in a config name such as etf2l_6v6_koth. start and end
// bound the mode within the name. Configs named for no mode, such as
// etf2l_ultiduo, return ConfigMode_Unknown.
ConfigMode GetConfigMode(const char[] cfgFile, int &start = 0, int &end = 0)
{
    int len = strlen(cfgFile);
    int partStart = 0;
    for (int i = 0; i <= len; i++)
    {
        if (i < len && cfgFile[i] != '_')
            continue;

        for (int t = 0; t < sizeof(g_sConfigModeTokens); t++)
        {
            int tokenLen = strlen(g_sConfigModeTokens[t]);
            if (i - partStart == tokenLen &&
                strncmp(cfgFile[partStart], g_sConfigModeTokens[t], tokenLen, false) == 0)
            {
                start = partStart;
                end = i;
                return g_iConfigModeTokenModes[t];
            }
        }
        partStart = i + 1;
    }
    return ConfigMode_Unknown;
}

// Gets the current map's game mode from the game rules, which the game sets
// from the map's entities, and its name as shown to players. Returns
// ConfigMode_Unknown for modes no config is named for, and for maps this
// cannot tell apart.
ConfigMode GetMapMode(char[] name, int nameSize)
{
    char map[PLATFORM_MAX_PATH];
    GetCurrentMap(map, sizeof(map));
    for (int i = 0; i < sizeof(g_sOwnFormatMapNames); i++)
    {
        if (StrContains(map, g_sOwnFormatMapNames[i], false) != -1)
            return ConfigMode_Unknown;
    }

    if (FindEntityByClassname(-1, "tf_gamerules") == -1)
        return ConfigMode_Unknown;

    if (GameRules_GetProp("m_bPlayingHybrid_CTF_CP") || GameRules_GetProp("m_bPlayingSpecialDeliveryMode"))
        return ConfigMode_Unknown;

    if (GameRules_GetProp("m_bPlayingKoth"))
    {
        strcopy(name, nameSize, "KOTH");
        return ConfigMode_KOTH;
    }

    switch (GameRules_GetProp("m_nGameType"))
    {
        case TF_GAMETYPE_CTF:
        {
            strcopy(name, nameSize, "CTF");
            return ConfigMode_CTF;
        }
        case TF_GAMETYPE_ESCORT:
        {
            // Payload Race has two carts and is not played in stopwatch mode.
            // Its configs are named plr, such as etf2l_9v9_plr.
            if (GameRules_GetProp("m_bMultipleTrains"))
            {
                strcopy(name, nameSize, "Payload Race");
                return ConfigMode_PayloadRace;
            }

            strcopy(name, nameSize, "Payload");
            return ConfigMode_Stopwatch;
        }
        case TF_GAMETYPE_CP:
        {
            // On an Attack/Defend map RED starts with every point. The
            // default owner is the map's own value and does not change as
            // points are captured.
            int points = 0;
            int redPoints = 0;
            int ent = -1;
            while ((ent = FindEntityByClassname(ent, "team_control_point")) != -1)
            {
                points++;
                if (GetEntProp(ent, Prop_Data, "m_iDefaultOwner") == TF_TEAM_RED)
                    redPoints++;
            }

            if (points == 0)
                return ConfigMode_Unknown;

            if (redPoints == points)
            {
                strcopy(name, nameSize, "Attack/Defend");
                return ConfigMode_Stopwatch;
            }

            Format(name, nameSize, "%dCP", points);
            return ConfigMode_CP;
        }
    }
    return ConfigMode_Unknown;
}

// Finds the config for another mode in the same league and format as cfgFile,
// whose mode lies between start and end. The rest of the name is kept if such
// a config exists (rgl_6s_5cp_scrim -> rgl_6s_koth_scrim) and dropped
// otherwise (etf2l_9v9_koth_spooky -> etf2l_9v9_5cp). Returns false when
// neither exists: RGL's 6s 5CP configs, for one, all name a scrim or match
// type that a KOTH config name does not give.
bool FindConfigForMode(const char[] cfgFile, int start, int end, ConfigMode mode, char[] suggestion, int suggestionSize)
{
    char prefix[64];
    char rest[64];
    strcopy(prefix, sizeof(prefix), cfgFile);
    prefix[start] = '\0';
    strcopy(rest, sizeof(rest), cfgFile[end]);

    for (int attempt = 0; attempt < 2; attempt++)
    {
        for (int t = 0; t < sizeof(g_sConfigModeTokens); t++)
        {
            if (g_iConfigModeTokenModes[t] != mode)
                continue;

            Format(suggestion, suggestionSize, "%s%s%s", prefix, g_sConfigModeTokens[t], rest);
            if (IsAllowedConfig(suggestion))
                return true;
        }

        if (rest[0] == '\0')
            break;
        rest[0] = '\0';
    }

    suggestion[0] = '\0';
    return false;
}

bool IsAnyHumanInGame()
{
    for (int i = 1; i <= MaxClients; i++)
    {
        if (IsClientInGame(i) && !IsFakeClient(i))
            return true;
    }
    return false;
}

// Warns everyone if the loaded config is for another game mode than the
// current map. Returns false if no player is there to read it.
bool CheckConfigMismatch()
{
    if (!IsAnyHumanInGame())
        return false;

    char map[PLATFORM_MAX_PATH];
    char mapName[PLATFORM_MAX_PATH];
    GetCurrentMap(map, sizeof(map));
    if (!GetMapDisplayName(map, mapName, sizeof(mapName)))
        strcopy(mapName, sizeof(mapName), map);

    // Every config but summon_reset is for matches between players, with
    // settings such as SOAP DM or an item whitelist. The whitelist applies in
    // Mann vs. Machine too, which the game plays in tournament mode.
    if (IsMannVsMachine())
    {
        if (StrEqual(g_sCurrentConfig, "none"))
            return true;

        PrintToChatAll(
            "\x01[\x07FF6600Summon\x01] \x07FF6666Config mismatch: \x07FFFF00%s\x01 is Mann vs. Machine, but the config is \x07FFFF00%s\x01.",
            mapName,
            g_sCurrentConfig
        );
        PrintToChatAll("\x01[\x07FF6600Summon\x01] The reservation owner can load \x0799FF99!config summon_reset\x01 instead.");
        return true;
    }

    int start, end;
    ConfigMode configMode = GetConfigMode(g_sCurrentConfig, start, end);
    if (configMode == ConfigMode_Unknown)
        return true;

    char mapModeName[32];
    ConfigMode mapMode = GetMapMode(mapModeName, sizeof(mapModeName));
    if (mapMode == ConfigMode_Unknown || mapMode == configMode)
        return true;

    PrintToChatAll(
        "\x01[\x07FF6600Summon\x01] \x07FF6666Config mismatch: \x07FFFF00%s\x01 is %s, but the config is \x07FFFF00%s\x01.",
        mapName,
        mapModeName,
        g_sCurrentConfig
    );

    char suggestion[64];
    if (FindConfigForMode(g_sCurrentConfig, start, end, mapMode, suggestion, sizeof(suggestion)))
    {
        PrintToChatAll(
            "\x01[\x07FF6600Summon\x01] The reservation owner can load \x0799FF99!config %s\x01 instead.",
            suggestion
        );
    }
    else
    {
        PrintToChatAll("\x01[\x07FF6600Summon\x01] The reservation owner can load another with \x0799FF99!config\x01.");
    }
    return true;
}

void ScheduleConfigMismatchCheck(float delay)
{
    if (g_hConfigMismatchTimer != INVALID_HANDLE)
    {
        KillTimer(g_hConfigMismatchTimer);
    }
    g_hConfigMismatchTimer = CreateTimer(delay, Timer_ConfigMismatch, _, TIMER_FLAG_NO_MAPCHANGE);
}

public Action Timer_ConfigMismatch(Handle timer)
{
    g_hConfigMismatchTimer = INVALID_HANDLE;
    // A team that readied up in the meantime has had the warning already.
    // With nobody on the server, the next player to join starts the check
    // again.
    if (!g_bConfigMismatchChecked && CheckConfigMismatch())
        g_bConfigMismatchChecked = true;
    return Plugin_Stop;
}

public void Event_TournamentStateUpdate(Event event, const char[] name, bool dontBroadcast)
{
    // The event also reports team name changes and teams that unready.
    if (event.GetBool("namechange") || event.GetInt("readystate") == 0)
        return;

    if (g_bConfigMismatchReadyChecked)
        return;

    // The last moment a wrong config is cheap to fix. This also stands in for
    // a check still waiting on its timer.
    g_bConfigMismatchReadyChecked = true;
    g_bConfigMismatchChecked = true;
    CheckConfigMismatch();
}

// ============================================================================
// Auto Config
// ============================================================================

// With Auto on, Summon picks the config: the league's config for the map's
// game mode, as 6v6 until both teams have AUTO_HIGHLANDER_TEAM_SIZE players
// and as Highlander from then on. It loads a new one at each map start, and
// once when the teams grow, but never during a live match, since league
// configs restart the tournament. The league comes from the server's region;
// the backend sends "sm_config auto_<league>" or names it in its reply to
// player updates.

// League keys, as the backend sends them, and their names in the menus.
static const char g_sAutoLeagueNames[][][] = {
    { "etf2l", "ETF2L" },
    { "rgl", "RGL" },
    { "ozfortress", "ozfortress" }
};

// The config Auto loads for each league and kind of map. Kinds are the format
// and the mode ("6v6_koth", "hl_stopwatch"), or a map's own format
// ("ultiduo"). RGL's 6s 5CP and KOTH configs come in scrim and match
// versions; a reservation is for scrims. A kind a league has no config for
// keeps the loaded config, and the mismatch warning says so.
static const char g_sAutoConfigs[][][] = {
    { "etf2l", "6v6_cp", "etf2l_6v6_5cp" },
    { "etf2l", "6v6_koth", "etf2l_6v6_koth" },
    { "etf2l", "6v6_stopwatch", "etf2l_6v6_stopwatch" },
    { "etf2l", "6v6_ctf", "etf2l_6v6_ctf" },
    { "etf2l", "hl_cp", "etf2l_9v9_5cp" },
    { "etf2l", "hl_koth", "etf2l_9v9_koth" },
    { "etf2l", "hl_stopwatch", "etf2l_9v9_stopwatch" },
    { "etf2l", "hl_ctf", "etf2l_9v9_ctf" },
    { "etf2l", "ultiduo", "etf2l_ultiduo" },
    { "etf2l", "bball", "etf2l_bball" },
    { "rgl", "6v6_cp", "rgl_6s_5cp_scrim" },
    { "rgl", "6v6_koth", "rgl_6s_koth_scrim" },
    { "rgl", "6v6_stopwatch", "rgl_6s_stopwatch" },
    { "rgl", "hl_cp", "rgl_HL_5cp_scrim" },
    { "rgl", "hl_koth", "rgl_HL_koth" },
    { "rgl", "hl_stopwatch", "rgl_HL_stopwatch" },
    { "rgl", "ultiduo", "rgl_ud_ultiduo" },
    { "ozfortress", "6v6_cp", "ozfortress_6v6_5cp" },
    { "ozfortress", "6v6_koth", "ozfortress_6v6_koth" },
    { "ozfortress", "hl_cp", "ozfortress_hl_5cp" },
    { "ozfortress", "hl_koth", "ozfortress_hl_koth" },
    { "ozfortress", "hl_stopwatch", "ozfortress_hl_stopwatch" },
    { "ozfortress", "ultiduo", "ozfortress_ultiduo" },
    { "ozfortress", "bball", "ozfortress_bball" }
};

bool IsAutoConfigLeague(const char[] league)
{
    for (int i = 0; i < sizeof(g_sAutoLeagueNames); i++)
    {
        if (StrEqual(league, g_sAutoLeagueNames[i][0]))
            return true;
    }
    return false;
}

// Gets the menu name of Auto's league. Returns false while it is unknown.
bool GetAutoConfigLeagueName(char[] name, int nameSize)
{
    for (int i = 0; i < sizeof(g_sAutoLeagueNames); i++)
    {
        if (StrEqual(g_sAutoLeague, g_sAutoLeagueNames[i][0]))
        {
            strcopy(name, nameSize, g_sAutoLeagueNames[i][1]);
            return true;
        }
    }
    return false;
}

// "auto" or "auto_<league>". No config file is named like this: configs need
// a league prefix.
bool IsAutoConfigArgument(const char[] arg)
{
    return StrEqual(arg, "auto", false) || strncmp(arg, "auto_", 5, false) == 0;
}

// Gets the kind of the current map for g_sAutoConfigs, and its mode as shown
// to players. formatBased is false for maps with their own format, which
// Highlander does not change. Returns false for maps Auto has no kind for.
bool GetAutoConfigKind(char[] kind, int kindSize, char[] modeName, int modeNameSize, bool &formatBased)
{
    char map[PLATFORM_MAX_PATH];
    GetCurrentMap(map, sizeof(map));

    formatBased = false;
    if (IsMannVsMachine())
    {
        strcopy(kind, kindSize, "mvm");
        strcopy(modeName, modeNameSize, "Mann vs. Machine");
        return true;
    }
    if (StrContains(map, "ultiduo", false) != -1)
    {
        strcopy(kind, kindSize, "ultiduo");
        strcopy(modeName, modeNameSize, "Ultiduo");
        return true;
    }
    if (StrContains(map, "bball", false) != -1 || StrContains(map, "ballin", false) != -1)
    {
        strcopy(kind, kindSize, "bball");
        strcopy(modeName, modeNameSize, "BBall");
        return true;
    }

    // GetMapMode leaves the other maps with their own format, such as
    // Ultitrio and KOTF, as unknown.
    ConfigMode mode = GetMapMode(modeName, modeNameSize);
    char modeToken[16];
    switch (mode)
    {
        case ConfigMode_CP: strcopy(modeToken, sizeof(modeToken), "cp");
        case ConfigMode_KOTH: strcopy(modeToken, sizeof(modeToken), "koth");
        case ConfigMode_Stopwatch: strcopy(modeToken, sizeof(modeToken), "stopwatch");
        case ConfigMode_CTF: strcopy(modeToken, sizeof(modeToken), "ctf");
        default: return false;
    }

    formatBased = true;
    Format(kind, kindSize, "%s_%s", g_bAutoHighlander ? "hl" : "6v6", modeToken);
    return true;
}

// Finds Auto's config for a kind of map. Returns false if the league has none
// or the server lacks the file.
bool FindAutoConfig(const char[] kind, char[] cfgFile, int cfgFileSize)
{
    // Mann vs. Machine is played against the game's robots, which no league
    // config is for, so every league gets the server's defaults.
    if (StrEqual(kind, "mvm"))
    {
        strcopy(cfgFile, cfgFileSize, "summon_reset");
        if (IsAllowedConfig(cfgFile))
            return true;
        cfgFile[0] = '\0';
        return false;
    }

    for (int i = 0; i < sizeof(g_sAutoConfigs); i++)
    {
        if (StrEqual(g_sAutoConfigs[i][0], g_sAutoLeague) && StrEqual(g_sAutoConfigs[i][1], kind))
        {
            if (!IsAllowedConfig(g_sAutoConfigs[i][2]))
                break;
            strcopy(cfgFile, cfgFileSize, g_sAutoConfigs[i][2]);
            return true;
        }
    }
    cfgFile[0] = '\0';
    return false;
}

// Loads Auto's config for the current map unless it is loaded already.
// Returns true if it loaded one. With announce, says what Auto did even if it
// changed nothing, for when it is turned on.
bool ApplyAutoConfig(bool announce)
{
    char kind[32];
    char modeName[32];
    char cfgFile[64];
    bool formatBased;
    bool found = GetAutoConfigKind(kind, sizeof(kind), modeName, sizeof(modeName), formatBased)
        && FindAutoConfig(kind, cfgFile, sizeof(cfgFile));

    if (!found)
    {
        char leagueName[32];
        GetAutoConfigLeagueName(leagueName, sizeof(leagueName));
        LogMessage("[summon] Auto config: no %s config for this map; keeping %s", leagueName, g_sCurrentConfig);
        if (announce)
        {
            PrintToChatAll(
                "\x01[\x07FF6600Summon\x01] \x0799FF99Auto config is on.\x01 No %s config suits this map, so \x07FFFF00%s\x01 stays loaded.",
                leagueName,
                g_sCurrentConfig
            );
        }
        return false;
    }

    // summon_reset shows as none once loaded. A server no config has been
    // loaded on yet shows as none too, and has the same defaults.
    if (StrEqual(cfgFile, g_sCurrentConfig)
        || (StrEqual(cfgFile, "summon_reset") && StrEqual(g_sCurrentConfig, "none")))
    {
        if (announce)
        {
            PrintToChatAll(
                "\x01[\x07FF6600Summon\x01] \x0799FF99Auto config is on:\x01 \x07FFFF00%s\x01 suits this map.",
                cfgFile
            );
        }
        return false;
    }

    g_bAutoExecuting = true;
    ExecuteConfig(cfgFile);
    g_bAutoExecuting = false;
    LogMessage("[summon] Auto config: loaded %s (%s)", cfgFile, kind);

    if (announce)
    {
        PrintToChatAll(
            "\x01[\x07FF6600Summon\x01] \x0799FF99Auto config is on:\x01 loaded \x07FFFF00%s\x01 for %s.",
            cfgFile,
            modeName
        );
    }
    else
    {
        PrintToChatAll(
            "\x01[\x07FF6600Summon\x01] \x0799FF99Auto config:\x01 loaded \x07FFFF00%s\x01 for %s.",
            cfgFile,
            modeName
        );
    }
    return true;
}

bool BothTeamsAtHighlanderSize()
{
    return GetTeamClientCount(TF_TEAM_RED) >= AUTO_HIGHLANDER_TEAM_SIZE
        && GetTeamClientCount(TF_TEAM_BLUE) >= AUTO_HIGHLANDER_TEAM_SIZE;
}

// Turns Auto on. arg is "auto", which needs the league to be known, or
// "auto_<league>". Returns false if the league is unknown.
bool EnableAutoConfig(const char[] arg)
{
    if (strncmp(arg, "auto_", 5, false) == 0)
    {
        char league[sizeof(g_sAutoLeague)];
        strcopy(league, sizeof(league), arg[5]);
        if (!IsAutoConfigLeague(league))
            return false;
        strcopy(g_sAutoLeague, sizeof(g_sAutoLeague), league);
    }
    else if (!IsAutoConfigLeague(g_sAutoLeague))
    {
        return false;
    }

    // Turning Auto on again starts over from the teams as they are now.
    g_bAutoConfig = true;
    g_bAutoHighlander = BothTeamsAtHighlanderSize();
    if (!ApplyAutoConfig(true))
        SendPlayerUpdate();

    PrintToChatAll(
        "\x01[\x07FF6600Summon\x01] Auto config follows the map, and switches to Highlander once both teams have %d or more players.",
        AUTO_HIGHLANDER_TEAM_SIZE
    );
    return true;
}

// Switches Auto to Highlander once both teams are big enough. Called every
// second outside live matches.
void CheckAutoHighlander()
{
    if (!g_bAutoConfig || g_bAutoHighlander || !BothTeamsAtHighlanderSize())
        return;

    char kind[32];
    char modeName[32];
    bool formatBased;
    if (GetAutoConfigKind(kind, sizeof(kind), modeName, sizeof(modeName), formatBased) && !formatBased)
        return;

    g_bAutoHighlander = true;
    PrintToChatAll(
        "\x01[\x07FF6600Summon\x01] \x0799FF99Both teams have %d or more players,\x01 so Auto config switches to Highlander.",
        AUTO_HIGHLANDER_TEAM_SIZE
    );
    ApplyAutoConfig(false);
}

// ============================================================================
// RCON Commands (triggered by Go agent)
// ============================================================================

public Action Command_ReservationWarning(int args)
{
    if (args < 1)
    {
        return Plugin_Handled;
    }

    char arg[16];
    GetCmdArg(1, arg, sizeof(arg));
    int minutes = StringToInt(arg);

    if (minutes == 1)
    {
        PrintToChatAll("\x01[\x07FF6600Summon\x01] \x07FF6666This reservation ends in 1 minute!");
    }
    else
    {
        PrintToChatAll("\x01[\x07FF6600Summon\x01] \x07FFFF00This reservation ends in %d minutes.", minutes);
    }

    return Plugin_Handled;
}

public Action Command_ReservationEnding(int args)
{
    PrintToChatAll("\x01[\x07FF6600Summon\x01] \x0799FF99Reservation ending now. Thanks for playing!");
    CreateTimer(5.0, Timer_KickAll);

    return Plugin_Handled;
}

// ============================================================================
// Upload Link Reporting (logs.tf / demos.tf / MGE duel logs)
// ============================================================================

public void LogUploaded(bool success, const char[] logid, const char[] url)
{
    if (!success || strlen(logid) == 0 || strlen(url) == 0)
        return;

    ReportUploadLink("log", logid, url);
}

public int DemoUploaded(bool success, const char[] demoid, const char[] url)
{
    if (!success || strlen(demoid) == 0 || strlen(url) == 0)
        return 0;

    ReportUploadLink("demo", demoid, url);
    return 0;
}

// Forward from MGE Logs (mge_logs.smx), which uploads one log per MGE duel.
// tf2-summon adds the forward with a patch; see MGELogs_OnLogUploaded in its
// mge_logs.inc. A failed upload is retried later, so a link can arrive well
// after its duel ended.
public void MGELogs_OnLogUploaded(const char[] matchId, const char[] url)
{
    if (strlen(matchId) == 0 || strlen(url) == 0)
        return;

    ReportUploadLink("mge_log", matchId, url);
}

void ReportUploadLink(const char[] type, const char[] externalId, const char[] uploadUrl)
{
    char backendURL[256];
    char apiKey[64];

    g_cvBackendURL.GetString(backendURL, sizeof(backendURL));
    g_cvAPIKey.GetString(apiKey, sizeof(apiKey));

    int reservationNumber = g_cvReservationNumber.IntValue;

    if (strlen(backendURL) == 0 || strlen(apiKey) == 0 || reservationNumber == 0)
        return;

    // Normalize URL to https
    char normalizedUrl[256];
    if (strncmp(uploadUrl, "http://", 7) == 0)
    {
        Format(normalizedUrl, sizeof(normalizedUrl), "https://%s", uploadUrl[7]);
    }
    else
    {
        strcopy(normalizedUrl, sizeof(normalizedUrl), uploadUrl);
    }

    // Build payload
    JSONObject body = new JSONObject();
    body.SetString("type", type);
    body.SetString("external_id", externalId);
    body.SetString("url", normalizedUrl);

    // Send HTTP POST
    char reqUrl[512];
    Format(reqUrl, sizeof(reqUrl), "%s/internal/reservations/%d/uploads", backendURL, reservationNumber);

    HTTPRequest request = new HTTPRequest(reqUrl);
    request.SetHeader("X-API-Key", apiKey);
    request.SetHeader("Content-Type", "application/json");
    request.Post(body, OnUploadLinkResponse);
    delete body;
}

public void OnUploadLinkResponse(HTTPResponse response, any data, const char[] error)
{
    if (strlen(error) > 0)
    {
        LogError("[summon] Failed to report upload link: %s", error);
        return;
    }

    if (response.Status != HTTPStatus_OK)
    {
        LogError("[summon] Backend returned HTTP %d for upload link", response.Status);
    }
}
