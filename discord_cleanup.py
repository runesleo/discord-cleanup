#!/usr/bin/env python3
"""
Discord Server Cleanup Tool

Batch leave Discord servers you no longer need.
Works with your browser's Discord session — no bot required.

Usage:
    python discord_cleanup.py list                    # List all servers
    python discord_cleanup.py list --category         # List with auto-categorization
    python discord_cleanup.py cleanup                 # Interactive cleanup (dry-run first)
    python discord_cleanup.py cleanup --execute       # Actually leave servers
    python discord_cleanup.py leave <server_id>       # Leave a specific server
    python discord_cleanup.py leave <id1> <id2> ...   # Leave multiple servers

Token:
    Set DISCORD_TOKEN env var, put it in .env, or pass --token <token>

    To get your token from Chrome DevTools:
    1. Open Discord in browser, press F12
    2. Go to Network tab, click any request to discord.com
    3. Find "Authorization" header, copy the value
"""

import argparse
import http.client
import json
import math
import os
import re
import ssl
import sys
import tempfile
import time
import urllib.request
import urllib.error
from contextlib import closing

API_BASE = "https://discord.com/api/v10"
RATE_LIMIT_PAUSE = 1.0  # seconds between leave requests
ENV_FILE = os.path.join(os.path.dirname(__file__) or ".", ".env")
REQUEST_FAILED = object()
LEAVE_GUILD_DATA = {"lurking": False}
NETWORK_RETRY_DELAY = 3
NETWORK_RETRY_ATTEMPTS = 3
REQUEST_TIMEOUT = 30
RATE_LIMIT_RETRY_ATTEMPTS = 5
MAX_RETRY_AFTER = 300.0


def load_env_file(path=ENV_FILE):
    """Load simple KEY=VALUE pairs from a local .env file."""
    try:
        with open(path, encoding="utf-8") as env_file:
            for raw_line in env_file:
                line = raw_line.strip().removeprefix("export ").strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue

                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip()
                if len(value) >= 2 and value[0] in "'\"" and value[-1] == value[0]:
                    value = value[1:-1]
                if key and key not in os.environ:
                    os.environ[key] = value
    except FileNotFoundError:
        return
    except (OSError, UnicodeError) as exc:
        print(f"Warning: cannot read {path}: {exc}")


def is_valid_snowflake(value):
    return isinstance(value, str) and re.fullmatch(r"[1-9][0-9]*", value) is not None


def load_whitelist(path):
    """Validate every ID before using the whitelist to plan any leaves."""
    try:
        with open(path, encoding="utf-8") as source:
            entries = json.load(source)
        if not isinstance(entries, list):
            raise ValueError("expected a JSON list of server IDs")

        ids = set()
        for index, entry in enumerate(entries):
            if isinstance(entry, str):
                entry = entry.strip()
            elif type(entry) is int:
                entry = str(entry)
            if not is_valid_snowflake(entry):
                raise ValueError(f"invalid server ID at index {index}")
            ids.add(entry)
        return ids
    except (OSError, ValueError, RecursionError) as exc:
        print(f"Error loading whitelist {path}: {exc}")
        sys.exit(1)


def save_whitelist(path, ids):
    """Publish a complete default whitelist only if the path is still free."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=os.path.dirname(path) or ".", delete=False
        ) as output:
            temporary = output.name
            json.dump(sorted(ids), output, indent=2)
        try:
            os.link(temporary, path)
        except FileExistsError:
            return False
        return True
    except OSError as exc:
        print(f"Error saving whitelist {path}: {exc}")
        sys.exit(1)
    finally:
        if temporary:
            try:
                os.unlink(temporary)
            except OSError as exc:
                print(f"Warning: cannot remove {temporary}: {exc}")


def configure_console_output():
    """Avoid crashing when Windows console cannot encode server names or symbols."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            reconfigure(errors="replace")


def build_https_opener():
    """Use OS trust stores explicitly to avoid missing OpenSSL cafile paths on Windows."""
    context = ssl.create_default_context()
    context.load_default_certs()
    return urllib.request.build_opener(urllib.request.HTTPSHandler(context=context))


def _read_error_body(err):
    try:
        body = err.read()
    except (OSError, http.client.HTTPException):
        return b""
    return body if isinstance(body, (bytes, bytearray)) else b""


def retry_delay(error):
    """Prefer Discord's JSON delay, then a numeric Retry-After header."""
    try:
        payload = json.loads(_read_error_body(error))
    except (ValueError, RecursionError):
        payload = None
    body_delay = payload.get("retry_after") if isinstance(payload, dict) else None
    header = (error.headers or {}).get("Retry-After")
    for value in (body_delay, header):
        if isinstance(value, bool):
            continue
        try:
            seconds = float(value)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(seconds) and seconds >= 0:
            return min(seconds, MAX_RETRY_AFTER)
    return 5.0


def api_request(method, endpoint, token, data=None, attempt=1, opener=None):
    """Make a Discord API request."""
    url = f"{API_BASE}{endpoint}"
    headers = {
        "Authorization": token,
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "X-Discord-Locale": "en-US",
        "X-Discord-Timezone": "Asia/Shanghai",
    }

    if data is not None:
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, method=method, headers=headers)
    if data is not None:
        req.data = json.dumps(data).encode("utf-8")

    request_opener = opener if opener is not None else build_https_opener()

    options = {}
    if isinstance(request_opener, urllib.request.OpenerDirector):
        options["timeout"] = REQUEST_TIMEOUT

    rate_limit_attempt = attempt
    network_attempt = attempt
    while True:
        try:
            try:
                with request_opener.open(req, **options) as resp:
                    if resp.status == 204:
                        return None
                    return json.loads(resp.read())
            except urllib.error.HTTPError as exc:
                with closing(exc):
                    if exc.code == 401:
                        print("Error: Invalid token. Please check your Discord token.")
                        sys.exit(1)
                    if exc.code != 429:
                        body = _read_error_body(exc).decode(errors="replace")
                        print(f"Error {exc.code}: {body}")
                        return REQUEST_FAILED
                    if rate_limit_attempt >= RATE_LIMIT_RETRY_ATTEMPTS:
                        print(f"Error: rate limit (429) persisted after {rate_limit_attempt} attempts.")
                        return REQUEST_FAILED
                    delay = retry_delay(exc)
                    rate_limit_attempt += 1
                print(f"  Rate limited, waiting {delay}s...")
            except (ValueError, RecursionError) as exc:
                print(f"Error: invalid JSON response: {exc}")
                return REQUEST_FAILED
        except (OSError, http.client.HTTPException) as exc:
            # URLError and TimeoutError both inherit from OSError.
            if network_attempt >= NETWORK_RETRY_ATTEMPTS:
                print(f"Error: network request failed after {network_attempt} attempts: {exc}")
                return REQUEST_FAILED
            network_attempt += 1
            delay = NETWORK_RETRY_DELAY
            print(f"  Network error: {getattr(exc, 'reason', exc)}. Retrying in {delay}s...")
        time.sleep(delay)


def get_guilds(token):
    """Fetch all guilds the user is in."""
    guilds = {}
    after = None
    seen = set()

    while True:
        endpoint = "/users/@me/guilds?limit=200"
        if after:
            endpoint += f"&after={after}"

        batch = api_request("GET", endpoint, token)
        if batch is REQUEST_FAILED:
            return REQUEST_FAILED
        if not isinstance(batch, list) or any(
            not isinstance(g, dict) or not is_valid_snowflake(g.get("id"))
            for g in batch
        ):
            print("Error: unexpected guild list response.")
            return REQUEST_FAILED

        if not batch:
            break
        after = batch[-1]["id"]
        if after in seen:
            print("Error: guild pagination repeated a cursor.")
            return REQUEST_FAILED
        seen.add(after)
        for guild in batch:
            guilds.setdefault(guild["id"], guild)
        if len(batch) < 200:
            break

    return list(guilds.values())


def get_user_info(token):
    """Get current user info to verify token."""
    user = api_request("GET", "/users/@me", token)
    if user is REQUEST_FAILED:
        return None
    return user


def guild_name(guild):
    name = guild.get("name")
    return name if isinstance(name, str) and name else "(unnamed)"


def categorize_guild(guild):
    """Auto-categorize a guild based on name patterns."""
    name = guild_name(guild).lower()

    categories = {
        "Airdrop/DeFi": ["airdrop", "defi", "swap", "bridge", "zk", "layer", "l2",
                         "arb", "op ", "starknet", "scroll", "linea", "blast", "zora",
                         "eigen", "ethena", "pendle"],
        "NFT": ["nft", "ape", "punk", "azuki", "doodle", "art", "mint", "opensea"],
        "GameFi": ["game", "guild", "play", "quest", "axie"],
        "Node/Infra": ["node", "validator", "rpc", "infra", "oracle"],
        "Trading": ["trade", "signal", "alpha", "whale", "dex", "perp", "futures"],
        "DAO": ["dao", "governance", "vote", "treasury"],
        "Dev/Tools": ["dev", "hack", "build", "github", "code", "sdk", "api"],
    }

    for category, keywords in categories.items():
        if any(kw in name for kw in keywords):
            return category

    return "Other"


def cmd_list(args, token):
    """List all servers."""
    guilds = get_guilds(token)
    if guilds is REQUEST_FAILED:
        sys.exit(1)

    if not guilds:
        print("No servers found.")
        return

    if args.category:
        # Group by category
        categorized = {}
        for g in guilds:
            cat = categorize_guild(g)
            categorized.setdefault(cat, []).append(g)

        print(f"\n{'='*60}")
        print(f" {len(guilds)} servers, auto-categorized")
        print(f"{'='*60}")

        for cat in sorted(categorized.keys()):
            servers = categorized[cat]
            print(f"\n[{cat}] ({len(servers)})")
            for g in servers:
                owner = " 👑" if g.get("owner") else ""
                print(f"  {g['id']}  {guild_name(g)}{owner}")
    else:
        print(f"\n{'='*60}")
        print(f" {len(guilds)} servers")
        print(f"{'='*60}\n")

        for g in guilds:
            owner = " 👑" if g.get("owner") else ""
            print(f"  {g['id']}  {guild_name(g)}{owner}")

    print(f"\n👑 = you own this server (cannot leave, only delete)")
    print(f"Total: {len(guilds)} servers\n")


def cmd_cleanup(args, token):
    """Interactive cleanup flow."""
    guilds = get_guilds(token)
    if guilds is REQUEST_FAILED:
        sys.exit(1)

    if not guilds:
        print("Nothing to leave." if args.execute else "No servers found.")
        return

    # Show categorized list
    categorized = {}
    for g in guilds:
        cat = categorize_guild(g)
        categorized.setdefault(cat, []).append(g)

    print(f"\n{'='*60}")
    print(f" Found {len(guilds)} servers")
    print(f"{'='*60}")

    for cat in sorted(categorized.keys()):
        servers = categorized[cat]
        print(f"\n[{cat}] ({len(servers)})")
        for g in servers:
            owner = " 👑" if g.get("owner") else ""
            print(f"  {g['id']}  {guild_name(g)}{owner}")

    # Load or create whitelist
    whitelist_file = os.path.join(os.path.dirname(__file__) or ".", "whitelist.json")
    whitelist_missing = False

    try:
        os.lstat(whitelist_file)
    except FileNotFoundError:
        whitelist_missing = True
        whitelist = set()
    except OSError as exc:
        print(f"Error checking whitelist {whitelist_file}: {exc}")
        sys.exit(1)
    else:
        whitelist = load_whitelist(whitelist_file)
        print(f"\nLoaded whitelist: {len(whitelist)} servers to keep")

    # Owned servers auto-whitelisted
    owned = {g["id"] for g in guilds if g.get("owner")}
    whitelist |= owned

    to_leave = [g for g in guilds if g["id"] not in whitelist]
    to_keep = [g for g in guilds if g["id"] in whitelist]

    print(f"\n--- Plan ---")
    print(f"  Keep:  {len(to_keep)} servers (whitelisted + owned)")
    print(f"  Leave: {len(to_leave)} servers")

    if to_leave:
        print(f"\nServers to leave:")
        for g in to_leave:
            print(f"  ❌ {guild_name(g)}")

    if not args.execute:
        print(f"\n⚠️  DRY RUN — no servers were left.")
        print(f"To execute: python {sys.argv[0]} cleanup --execute")
        print(f"\nTo customize, edit {whitelist_file} (list of server IDs to keep)")

        # Save default whitelist if none exists
        if whitelist_missing and save_whitelist(whitelist_file, owned):
            print(f"Created {whitelist_file} with {len(owned)} owned servers.")
            print(f"Add server IDs you want to keep, then re-run with --execute.")
        return

    if not to_leave:
        print("Nothing to leave.")
        return

    try:
        confirm = input(f"\nLeave {len(to_leave)} servers? Type 'yes' to confirm: ")
    except (EOFError, KeyboardInterrupt):
        print("Cancelled.")
        return
    if confirm.strip().lower() != "yes":
        print("Cancelled.")
        return

    success = 0
    failed = 0

    for g in to_leave:
        print(f"  Leaving {guild_name(g)}...", end=" ", flush=True)
        result = api_request("DELETE", f"/users/@me/guilds/{g['id']}", token, data=LEAVE_GUILD_DATA)
        if result is None:  # 204 No Content = success
            print("✅")
            success += 1
        elif result is REQUEST_FAILED:
            print("failed")
            failed += 1
        else:
            print(f"unexpected response: {result}")
            failed += 1
        time.sleep(RATE_LIMIT_PAUSE)

    print(f"\nDone: {success} left, {failed} failed")
    print(f"Remaining: {len(guilds) - success} servers")
    if failed:
        sys.exit(1)


def cmd_leave(args, token):
    """Leave specific servers by ID."""
    if not args.server_ids:
        print("Error: provide at least one server ID")
        sys.exit(1)

    # Verify servers exist
    guilds = get_guilds(token)
    if guilds is REQUEST_FAILED:
        sys.exit(1)
    guilds = {g["id"]: g for g in guilds}

    failed = False
    for sid in dict.fromkeys(value.strip() for value in args.server_ids):
        if sid not in guilds:
            print(f"  ⚠️  {sid} — not in your server list, skipping")
            continue

        g = guilds[sid]
        if g.get("owner"):
            print(f"  ⚠️  {guild_name(g)} — you own this server, cannot leave")
            continue

        print(f"  Leaving {guild_name(g)}...", end=" ", flush=True)
        result = api_request("DELETE", f"/users/@me/guilds/{sid}", token, data=LEAVE_GUILD_DATA)
        if result is None:
            print("✅")
        else:
            failed = True
            print("failed" if result is REQUEST_FAILED else f"unexpected response: {result}")
        time.sleep(RATE_LIMIT_PAUSE)
    if failed:
        sys.exit(1)


def main():
    configure_console_output()
    parser = argparse.ArgumentParser(
        description="Discord Server Cleanup Tool",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--token", help="Discord user token (or set DISCORD_TOKEN env / .env)")

    sub = parser.add_subparsers(dest="command")

    # list
    p_list = sub.add_parser("list", help="List all servers")
    p_list.add_argument("--category", "-c", action="store_true", help="Auto-categorize servers")

    # cleanup
    p_cleanup = sub.add_parser("cleanup", help="Interactive cleanup")
    p_cleanup.add_argument("--execute", action="store_true", help="Actually leave (default: dry-run)")

    # leave
    p_leave = sub.add_parser("leave", help="Leave specific servers")
    p_leave.add_argument("server_ids", nargs="+", help="Server IDs to leave")

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(0)

    load_env_file()

    # Get token
    token = args.token or os.environ.get("DISCORD_TOKEN")
    if not token:
        print("Error: Discord token required.")
        print("  Set DISCORD_TOKEN env var, put it in .env, or pass --token <token>")
        print("\n  To get your token:")
        print("  1. Open Discord in browser, press F12")
        print("  2. Network tab → click any request to discord.com")
        print("  3. Copy the 'Authorization' header value")
        sys.exit(1)

    # Verify token
    user = get_user_info(token)
    if not isinstance(user, dict) or "username" not in user or "id" not in user:
        print("Error: invalid user response.")
        sys.exit(1)
    print(f"Logged in as: {user['username']} ({user['id']})")

    # Route command
    if args.command == "list":
        cmd_list(args, token)
    elif args.command == "cleanup":
        cmd_cleanup(args, token)
    elif args.command == "leave":
        cmd_leave(args, token)


if __name__ == "__main__":
    main()
