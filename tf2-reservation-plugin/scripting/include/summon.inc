#if defined _summon_included
    #endinput
#endif
#define _summon_included

/**
 * Called when the reservation owner requests a map change, for example with
 * !changemap or the owner map menu.
 *
 * Summon does not change the level itself; a handler such as Map Downloader
 * performs the change. The return value is ignored.
 *
 * @param client        Client index of the reservation owner.
 * @param mapName       Requested map name.
 * @return              Ignored.
 */
forward Action Summon_OnMapChangeRequested(int client, const char[] mapName);

/**
 * Called by Map Downloader when a requested map is neither installed nor on
 * the download server.
 *
 * Summon handles it for the reservation owner by looking for maps whose names
 * contain the requested one.
 *
 * @param client        Client index of the player who requested the map, or 0
 *                      for the server console and RCON.
 * @param mapName       Requested map name.
 * @return              Plugin_Handled if the request was taken care of. Any
 *                      lower value makes Map Downloader fall back to an
 *                      installed map with a similar name, or report that the
 *                      map was not found.
 */
forward Action MapDownloader_OnMapNotFound(int client, const char[] mapName);

public SharedPlugin __pl_summon =
{
    name = "summon",
    file = "summon.smx",
#if defined REQUIRE_PLUGIN
    required = 1,
#else
    required = 0,
#endif
};
