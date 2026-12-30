#!/usr/bin/env python3
"""Register the /summon guild command with Discord.

Uses OAuth2 client_credentials with scope ``applications.commands.update``.
Pass ``--dry-run`` to inspect the command payload without contacting Discord.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

import httpx

DISCORD_API_BASE = "https://discord.com/api/v10"


def build_command_payload() -> list[dict]:
    """Return the /summon guild application command definition."""
    return [
        {
            "name": "summon",
            "description": "Book and manage your personal Summon TF2 server",
            "type": 1,
            "contexts": [0],  # GUILD only (no DMs)
            "options": [
                {
                    "name": "link",
                    "description": "Link your Discord account to your Steam account on Summon",
                    "type": 1,
                },
                {
                    "name": "book",
                    "description": "Book a TF2 server starting now",
                    "type": 1,
                    "options": [
                        {
                            "name": "location",
                            "description": "Server location",
                            "type": 3,
                            "required": True,
                            "autocomplete": True,
                        },
                        {
                            "name": "map",
                            "description": "Initial map",
                            "type": 3,
                            "required": True,
                            "autocomplete": True,
                        },
                        {
                            "name": "config",
                            "description": "Optional competitive config (or auto)",
                            "type": 3,
                            "required": False,
                            "autocomplete": True,
                        },
                    ],
                },
                {
                    "name": "status",
                    "description": "Check your current Discord booking",
                    "type": 1,
                },
                {
                    "name": "end",
                    "description": "End your current Discord booking",
                    "type": 1,
                },
            ],
        }
    ]


def register_guild_commands(
    *,
    application_id: str,
    client_secret: str,
    guild_id: str,
    api_base: str = DISCORD_API_BASE,
    client: httpx.Client | None = None,
) -> dict:
    """Exchange client credentials and PUT guild commands for one pilot guild."""
    commands = build_command_payload()
    own_client = client is None
    http = client or httpx.Client(timeout=15.0)
    try:
        token_resp = http.post(
            f"{api_base.rstrip('/')}/oauth2/token",
            data={
                "grant_type": "client_credentials",
                "scope": "applications.commands.update",
            },
            auth=(application_id, client_secret),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        token_resp.raise_for_status()
        access_token = token_resp.json()["access_token"]

        put_resp = http.put(
            f"{api_base.rstrip('/')}/applications/{application_id}/guilds/{guild_id}/commands",
            json=commands,
            headers={"Authorization": f"Bearer {access_token}"},
        )
        put_resp.raise_for_status()
        return put_resp.json()
    finally:
        if own_client:
            http.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Register /summon Discord guild commands")
    parser.add_argument("--dry-run", action="store_true", help="Print payload without calling Discord")
    parser.add_argument("--guild-id", default=os.environ.get("DISCORD_GUILD_ID", ""))
    parser.add_argument("--application-id", default=os.environ.get("DISCORD_APPLICATION_ID", ""))
    parser.add_argument("--client-secret", default=os.environ.get("DISCORD_CLIENT_SECRET", ""))
    args = parser.parse_args(argv)

    if args.dry_run:
        print(json.dumps(build_command_payload(), indent=2))
        return 0

    if not args.application_id or not args.client_secret or not args.guild_id:
        print(
            "Error: DISCORD_APPLICATION_ID, DISCORD_CLIENT_SECRET, and --guild-id are required.",
            file=sys.stderr,
        )
        return 2

    result = register_guild_commands(
        application_id=args.application_id,
        client_secret=args.client_secret,
        guild_id=args.guild_id,
    )
    print(f"Registered {len(result)} command(s) in guild {args.guild_id}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
