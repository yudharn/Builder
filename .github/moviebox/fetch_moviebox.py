#!/usr/bin/env python3
"""Download an exact MovieBox (com.community.oneroom) APK from Uptodown.

Usage: fetch_moviebox.py <version> <out.apk>

Finds the version's file ID on Uptodown's versions page / JSON API, then resolves
the direct download URL through Uptodown's mobile eAPI and downloads the APK.
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


BASE = "https://com-community-oneroom.en.uptodown.com"
API_HOST = os.environ.get("UPTODOWN_API_HOST", "https://www.uptodown.app")
CLIENT_VERSION = os.environ.get("UPTODOWN_API_CLIENT_VERSION", "739")
HMAC_KEY = os.environ.get(
    "UPTODOWN_API_HMAC_KEY", "MDGMXUMdvHJBG/vjdFgmqX6LUdy7ecfwvYNd0gyfOCs="
)
MOBILE_UA = os.environ.get(
    "UPTODOWN_API_USER_AGENT",
    "Dalvik/2.1.0 (Linux; U; Android 14; Pixel 8 Build/UQ1A.240205.004)",
)
CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
# Known app/file IDs as a fallback if the versions listing itself is unavailable.
KNOWN = {"4.0.03.1020.03": ("1000728728", "1229268575")}


def _blocked(data):
    if not data:
        return True
    head = data[:4096].lower()
    return (b"just a moment" in head or b"cf-chl-" in head
            or b"challenge-platform" in head)


def get(url, headers=None, timeout=45):
    h = {"User-Agent": CHROME_UA, "Accept-Language": "en-US,en;q=0.9"}
    if headers:
        h.update(headers)
    errors = []
    try:
        req = urllib.request.Request(url, headers=h)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read()
        if not _blocked(data):
            return data
        errors.append("blocked page")
    except Exception as e:  # noqa: BLE001
        errors.append(str(e))
    try:
        from curl_cffi import requests as curl_requests  # type: ignore
        r = curl_requests.get(url, headers=h, timeout=timeout, impersonate="chrome131")
        if r.status_code == 200 and not _blocked(r.content):
            return r.content
        errors.append(f"curl_cffi HTTP {r.status_code}")
    except Exception as e:  # noqa: BLE001
        errors.append(f"curl_cffi: {e}")
    raise RuntimeError(f"GET {url} failed: {'; '.join(errors)}")


def parse_versions_html(html):
    app_id = None
    m = re.search(r'data-code="(\d+)"', html)
    if m:
        app_id = m.group(1)
    versions = {}
    for m in re.finditer(r'data-version-id="(\d+)"', html):
        file_id = m.group(1)
        window = html[m.end():m.end() + 400]
        v = re.search(r'<span class="version">([^<]+)</span>', window)
        if not v:
            continue
        ver = v.group(1).strip()
        if ver:
            versions[ver] = file_id
    return app_id, versions


def parse_versions_json(payload):
    versions = {}
    for item in payload.get("data") or []:
        ver = str(item.get("version") or "").strip()
        file_id = item.get("fileID") or item.get("file_id")
        vurl = item.get("versionURL")
        if not file_id and isinstance(vurl, dict):
            file_id = vurl.get("versionID") or vurl.get("fileID")
        if not file_id and isinstance(vurl, str):
            m = re.search(r"/download/(\d+)", vurl)
            if m:
                file_id = m.group(1)
        if ver and file_id:
            versions[ver] = str(file_id).strip()
    return versions


def resolve_download_url(app_id, file_id):
    identifier = secrets.token_hex(8)
    ts = str(int(time.time()))
    form = {
        "identifier": identifier,
        "id_plataforma": "13",
        "lang": "en",
        "unixtime": ts,
        "hmac": hmac.new(HMAC_KEY.encode(), ts.encode(), hashlib.sha256).hexdigest(),
    }
    base_headers = {
        "User-Agent": MOBILE_UA,
        "Identificador": "Uptodown_Android",
        "Identificador-Version": CLIENT_VERSION,
        "Accept": "application/json",
    }
    req = urllib.request.Request(
        f"{API_HOST}/eapi/auth/token?identifier={identifier}",
        data=urllib.parse.urlencode(form).encode(),
        headers={**base_headers, "Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            auth = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Uptodown eAPI auth failed: HTTP {e.code}: {e.read()[:200]!r}")
    token = auth.get("token")
    if not token:
        raise RuntimeError(f"Uptodown eAPI auth returned no token: {str(auth)[:200]}")
    req = urllib.request.Request(
        f"{API_HOST}/eapi/apps/{app_id}/file/{file_id}/downloadUrl",
        headers={**base_headers, "Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Uptodown eAPI downloadUrl failed: HTTP {e.code}: {e.read()[:200]!r}")
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    url = (data or {}).get("downloadURL") or (data or {}).get("downloadUrl")
    if not url:
        raise RuntimeError(f"Uptodown eAPI response missing downloadURL: {str(body)[:200]}")
    return str(url)


def _valid_apk(path):
    if not os.path.exists(path) or os.path.getsize(path) < 5 * 1024 * 1024:
        return False
    with open(path, "rb") as f:
        return f.read(4) == b"PK\x03\x04"


def download(url, out):
    errors = []
    for attempt in range(1, 4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": MOBILE_UA, "Accept": "*/*"})
            with urllib.request.urlopen(req, timeout=180) as r:
                status = getattr(r, "status", 200)
                if status not in (200, 206):
                    raise RuntimeError(f"HTTP {status}")
                with open(out, "wb") as f:
                    while True:
                        chunk = r.read(65536)
                        if not chunk:
                            break
                        f.write(chunk)
            if _valid_apk(out):
                return os.path.getsize(out)
            errors.append(f"attempt {attempt}: downloaded data is not an APK")
        except Exception as e:  # noqa: BLE001
            errors.append(f"attempt {attempt}: {e}")
        try:
            os.remove(out)
        except OSError:
            pass
        time.sleep(attempt * 2)
    try:
        subprocess.run(
            ["curl", "-fL", "--retry", "3", "--retry-delay", "2", "--connect-timeout", "30",
             "-A", MOBILE_UA, "-o", out, url],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )
        if _valid_apk(out):
            return os.path.getsize(out)
        errors.append("curl: downloaded data is not an APK")
    except Exception as e:  # noqa: BLE001
        errors.append(f"curl: {e}")
    raise RuntimeError("Download failed: " + "; ".join(errors))


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    version, out = sys.argv[1:3]
    app_id = None
    versions = {}
    try:
        html = get(BASE + "/android/versions").decode("utf-8", "replace")
        app_id, versions = parse_versions_html(html)
        print(f"Uptodown versions page: app_id={app_id}, {len(versions)} versions listed")
    except Exception as e:  # noqa: BLE001
        print(f"::warning::Uptodown versions page unavailable ({e}); trying JSON listing")
    file_id = versions.get(version)
    if not file_id and app_id:
        for page in range(1, 13):
            try:
                raw = get(
                    f"{BASE}/android/apps/{app_id}/versions/{page}",
                    headers={"Accept": "application/json"},
                ).decode("utf-8", "replace")
                page_map = parse_versions_json(json.loads(raw))
            except Exception as e:  # noqa: BLE001
                print(f"Uptodown versions JSON page {page} failed: {e}")
                break
            if not page_map:
                break
            versions.update(page_map)
            if version in page_map:
                file_id = page_map[version]
                break
    if not file_id and version in KNOWN:
        app_id, file_id = KNOWN[version]
        print(f"Using known Uptodown IDs for MovieBox {version}")
    if not app_id or not file_id:
        seen = ", ".join(list(versions.keys())[:6])
        raise RuntimeError(
            f"MovieBox {version} not found on Uptodown (app_id={app_id}, seen: {seen})"
        )
    print(f"MovieBox {version}: app_id={app_id} file_id={file_id}")
    url = resolve_download_url(app_id, file_id)
    print(f"Download URL resolved: {url.split('?')[0]}")
    total = download(url, out)
    print(f"Downloaded {out} ({total / 1048576:.1f} MB)")


if __name__ == "__main__":
    main()
