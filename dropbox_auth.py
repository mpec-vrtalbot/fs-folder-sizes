#!/usr/bin/env python3
"""
Set up Dropbox OAuth to get a refresh token for long-running downloads.

This script will:
1. Open a browser for you to authorize the app
2. Get a refresh token that doesn't expire
3. Save credentials to .dropbox_credentials.json

Usage:
    python dropbox_auth.py --key YOUR_APP_KEY --secret YOUR_APP_SECRET

    Or with just app key (PKCE flow):
    python dropbox_auth.py --key YOUR_APP_KEY
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from dropbox import DropboxOAuth2FlowNoRedirect, Dropbox, common

# Dropbox app credentials - get these from the developer API in the account
CREDENTIALS_FILE = Path(".dropbox_credentials.json")
def save_credentials(credentials):
    """
    Save credentials to file
    """
    with open(CREDENTIALS_FILE, "w") as f:
        json.dump(credentials, f, indent=2)
    os.chmod(CREDENTIALS_FILE, 0o600)  # Secure the file
    print(f"Success! Credentials saved to {CREDENTIALS_FILE} (may need to enable viewing hidden files to see it)")

def load_credentials() -> dict | None:
    """Load saved OAuth credentials."""
    if CREDENTIALS_FILE.exists():
        with open(CREDENTIALS_FILE) as f:
            return json.load(f)
    return None

def create_dropbox_client(token: str = None) -> Dropbox:
    """Create Dropbox client, preferring OAuth credentials with refresh token."""
    credentials = load_credentials()

    dbx = None
    if credentials and credentials.get('refresh_token'):
        # Use OAuth with refresh token (auto-refreshes when expired)
        dbx = Dropbox(
            oauth2_refresh_token=credentials['refresh_token'],
            app_key=credentials['app_key'],
            app_secret=credentials['app_secret']
        )
    elif token:
        # Use provided access token (will expire)
        dbx = Dropbox(token)
        print("Access tokens expire every 4 hours. \nYou can run python dropbox_auth.py --key YOUR_APP_KEY --secret YOUR_APP_SECRET to create a .dropbox_credentials.json file that lasts longer.")
    if dbx is not None:
        root_namespace_id = dbx.users_get_current_account().root_info.root_namespace_id
        dbx = dbx.with_path_root(common.PathRoot.root(root_namespace_id))
    return dbx

def main():
    parser = argparse.ArgumentParser(
        description="Set up Dropbox OAuth for long-running tasks",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
    To get your App Key and App Secret:
    1. Go to https://www.dropbox.com/developers/apps
    2. Select your app (or create one with 'Scoped access' + 'Full Dropbox')
    3. Set 'Development Users' to 'only you', and enable 'Allow public clients' (to allow this script to save your credentials to a file).
    3. Under 'Permissions' tab, enable files.content.read and sharing.read
    4. Under 'Settings' tab, find 'App key' and 'App secret' (click 'Show')
    """
    )
    parser.add_argument("--key", required=True, help="Dropbox App Key")
    parser.add_argument("--secret", default=None, help="Dropbox App Secret (optional for PKCE)")
    parser.add_argument("--auth-code", default=None, help="Authorization code (if already obtained)")

    args = parser.parse_args()

    print("Starting Dropbox OAuth flow...")
    print()

    # Use PKCE flow (works with or without app secret)
    if args.secret:
        auth_flow = DropboxOAuth2FlowNoRedirect(
            args.key,
            consumer_secret=args.secret,
            token_access_type='offline',
            use_pkce=True,
        )
    else:
        auth_flow = DropboxOAuth2FlowNoRedirect(
            args.key,
            token_access_type='offline',
            use_pkce=True,
        )

    authorize_url = auth_flow.start()

    print("1. Go to this URL in your browser:")
    print()
    print(f"   {authorize_url}")
    print()
    print("2. Click 'Allow' to authorize the app")
    print("3. Copy the authorization code shown")
    print()

    if args.auth_code:
        auth_code = args.auth_code
    else:
        auth_code = input("Enter the authorization code here: ").strip()

    try:
        oauth_result = auth_flow.finish(auth_code)
    except Exception as e:
        print(f"Error: Could not complete authorization: {e}")
        sys.exit(1)

    # Save credentials
    credentials = {
        "app_key": args.key,
        "app_secret": args.secret,
        "refresh_token": oauth_result.refresh_token,
        "access_token": oauth_result.access_token,
        "expires_at": oauth_result.expires_at.isoformat() if oauth_result.expires_at else None,
    }

    save_credentials(credentials)
    
    # Verify it works
    if args.secret:
        dbx = Dropbox(
            oauth2_refresh_token=oauth_result.refresh_token,
            app_key=args.key,
            app_secret=args.secret
        )
    else:
        dbx = Dropbox(
            oauth2_refresh_token=oauth_result.refresh_token,
            app_key=args.key,
        )

    account = dbx.users_get_current_account()
    print(f"Authenticated as: {account.name.display_name}\n")

    print("You can now run scripts without having to update tokens manually every four hours.")
    print("The refresh token will automatically renew access tokens as needed.")
    print("Please keep your .dropbox_credentials.json file and its contents private.")

if __name__ == "__main__":
    main()
