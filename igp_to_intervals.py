#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
iGPSPORT (迹驰) to Intervals.icu Automatic FIT Sync Tool (App API Edition)
Designed for Liki4 by Nox (Gemini 3.5 Flash)

This script automatically pulls raw FIT files from iGPSPORT's modern Chinese App API
which contains high-end metrics (Left/Right Balance, Pedal Smoothness, Torque Effectiveness)
and pushes them directly to Intervals.icu, bypassing Strava's data-stripping REST API.

Requirements:
    pip install requests

Usage:
    export IGPSPORT_USERNAME="your_phone_number"
    export IGPSPORT_PASSWORD="your_igp_password"
    export INTERVALS_ATHLETE_ID="your_intervals_athlete_id"
    export INTERVALS_API_KEY="your_intervals_api_key"
    python igp_to_intervals.py
"""

import os
import sys
import json
import requests
from pathlib import Path

# Silence SSL warnings if proxy/fiddler is used
import urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Detect if running in GitHub Actions to store cache in current workspace directory for git commit persistence
if os.getenv("GITHUB_ACTIONS") or os.getenv("CACHE_IN_CWD"):
    CACHE_FILE = Path(".") / ".igp_to_intervals_cache.json"
else:
    CACHE_FILE = Path.home() / ".igp_to_intervals_cache.json"

class IGPToIntervalsSync:
    def __init__(self):
        self.igp_user = os.getenv("IGPSPORT_USERNAME")
        self.igp_pass = os.getenv("IGPSPORT_PASSWORD")
        self.intervals_id = os.getenv("INTERVALS_ATHLETE_ID")
        self.intervals_key = os.getenv("INTERVALS_API_KEY")
        
        self._validate_env()
        self.session = requests.Session()
        self.cache = self._load_cache()
        self.access_token = None

    def _validate_env(self):
        missing = []
        if not self.igp_user: missing.append("IGPSPORT_USERNAME")
        if not self.igp_pass: missing.append("IGPSPORT_PASSWORD")
        if not self.intervals_id: missing.append("INTERVALS_ATHLETE_ID")
        if not self.intervals_key: missing.append("INTERVALS_API_KEY")
        
        if missing:
            print(f"Error: Missing required environment variables: {', '.join(missing)}")
            print("Please export them before running the script.")
            sys.exit(1)

    def _load_cache(self):
        if CACHE_FILE.exists():
            try:
                with open(CACHE_FILE, "r") as f:
                    return set(json.load(f))
            except Exception as e:
                print(f"Warning: Failed to load cache file, starting fresh: {e}")
        return set()

    def _save_cache(self):
        try:
            with open(CACHE_FILE, "w") as f:
                json.dump(list(self.cache), f)
        except Exception as e:
            print(f"Error: Failed to save cache file: {e}")

    def login_igp_oauth(self):
        """Perform OAuth Password grant login using mobile client secrets."""
        print("Logging into iGPSPORT via App OAuth Gateway...")
        oauth_url = "https://oauth.zh.igpsport.com/connect/token"
        
        # Unofficial App Client Credentials
        client_id = "qiwu.mobile"
        client_secret = "0d9b5544-6871-2999-13a9-59198788054b"
        
        payload = {
            "grant_type": "password",
            "username": self.igp_user,
            "password": self.igp_pass,
            "scope": "openid offline_access mobile.api user.api device.api activity.api IdentityServerApi"
        }
        
        r = self.session.post(oauth_url, auth=(client_id, client_secret), data=payload)
        r.raise_for_status()
        res = r.json()
        
        self.access_token = res["access_token"]
        print("✓ iGPSPORT OAuth Login successful!")

    def fetch_igp_activities(self):
        """Fetch activities using the modern queryMyActivity endpoint."""
        print("Fetching iGPSPORT activities...")
        url = "https://prod.zh.igpsport.com/service/web-gateway/web-analyze/activity/queryMyActivity"
        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json"
        }
        params = {
            "reqType": 1,
            "sportType": 0,
            "pageNo": 1,
            "pageSize": 20,
            "sort": 1,
            "title": ""
        }
        
        r = self.session.get(url, headers=headers, params=params)
        r.raise_for_status()
        res = r.json()
        
        if res.get("code") != 0 or "data" not in res:
            raise RuntimeError(f"Failed to fetch activities: {res.get('message', 'Unknown error')}")
            
        activities = []
        for item in res["data"].get("rows", []):
            activities.append({
                "ride_id": str(item["rideId"]),
                "title": f"{item.get('startTime', '')} {item.get('title', 'Ride')}",
                "date": item.get("startTime")
            })
            
        print(f"Found {len(activities)} activities on iGPSPORT (Page 1).")
        return activities

    def get_download_url(self, ride_id):
        """Get the direct OSS download URL of the FIT file."""
        url = f"https://prod.zh.igpsport.com/service/web-gateway/web-analyze/activity/getDownloadUrl/{ride_id}"
        headers = {
            "Authorization": f"Bearer {self.access_token}"
        }
        r = self.session.get(url, headers=headers)
        r.raise_for_status()
        res = r.json()
        
        if res.get("code") != 0 or "data" not in res:
            raise RuntimeError(f"Failed to get download URL for Ride {ride_id}: {res.get('message')}")
            
        return res["data"]

    def download_fit(self, cdn_url):
        r = self.session.get(cdn_url)
        r.raise_for_status()
        return r.content

    def upload_to_intervals(self, fit_content, ride_id, title):
        print(f"Uploading Ride {ride_id} to Intervals.icu...")
        url = f"https://intervals.icu/api/v1/athlete/{self.intervals_id}/activities"
        
        # Authenticate with Basic Auth (API_KEY as username, actual key as password)
        auth = ("API_KEY", self.intervals_key)
        
        files = {
            "file": (f"ride_{ride_id}.fit", fit_content, "application/octet-stream")
        }
        
        r = requests.post(url, auth=auth, files=files)
        
        if r.status_code in (200, 201):
            res = r.json()
            print(f"✓ Successfully uploaded to Intervals.icu! Activity ID: {res.get('id', 'Unknown')}")
            return True
        elif r.status_code == 409: # Conflict / Already exists
            print(f"ℹ Intervals.icu reports Ride {ride_id} already exists on calendar.")
            return True
        else:
            print(f"Error: Upload failed with status {r.status_code}: {r.text}")
            return False

    def sync(self):
        self.login_igp_oauth()
        activities = self.fetch_igp_activities()
        
        # Sync in reverse chronological order (oldest to newest)
        new_syncs = 0
        for act in reversed(activities):
            ride_id = act["ride_id"]
            if ride_id in self.cache:
                continue
                
            print(f"\n--- Syncing New Activity: {act['title']} ---")
            try:
                cdn_url = self.get_download_url(ride_id)
                fit_bytes = self.download_fit(cdn_url)
                success = self.upload_to_intervals(fit_bytes, ride_id, act["title"])
                if success:
                    self.cache.add(ride_id)
                    self._save_cache()
                    new_syncs += 1
            except Exception as e:
                print(f"Error syncing Ride {ride_id}: {e}")
                
        print(f"\nSync complete. Synced {new_syncs} new activities.")

if __name__ == "__main__":
    sync_engine = IGPToIntervalsSync()
    sync_engine.sync()