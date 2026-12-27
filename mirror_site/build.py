#!/usr/bin/env python3
"""Build a static copy of tested, signed release files. No runtime proxy or user data."""
import base64
import hashlib
import html
import json
import re
import subprocess
import tempfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

REPO = "cheonsa1851-afk/shiftpay-pro-releases"
GITHUB_ROOT = f"https://github.com/{REPO}/releases/download/"
MAX_FILE = 500 * 1024 * 1024

class PublicReleaseRedirects(HTTPRedirectHandler):
    max_redirections = 5
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        u = urlsplit(newurl)
        if (u.scheme != "https" or u.username or u.password
                or u.port not in (None, 443) or u.fragment
                or not (u.hostname in ("release-assets.githubusercontent.com",
                                        "objects.githubusercontent.com")
                        or (u.hostname == "github.com"
                            and newurl.startswith(GITHUB_ROOT) and not u.query))):
            raise ValueError("Untrusted release redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)

OPENER = build_opener(PublicReleaseRedirects())

def get(url):
    if not url.startswith(GITHUB_ROOT):
        raise ValueError("Invalid primary release URL")
    return OPENER.open(Request(url, headers={"User-Agent": "ShiftPay-static-mirror",
                                             "Accept-Encoding": "identity"}), timeout=90)

def get_small(url):
    with get(url) as resp:
        data = resp.read(65537)
    if len(data) > 65536:
        raise ValueError("Manifest too large")
    return data

def verify_envelope(raw, key_text):
    envelope = json.loads(raw)
    payload = base64.b64decode(envelope["payload"], validate=True)
    sig = base64.b64decode(envelope["signature"], validate=True)
    key = base64.b64decode(key_text, validate=True)
    if len(key) != 32 or len(sig) != 64 or len(payload) > 32768:
        raise ValueError("Invalid release signature envelope")
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp)
        (p / "pub.der").write_bytes(bytes.fromhex("302a300506032b6570032100") + key)
        (p / "payload").write_bytes(payload)
        (p / "sig").write_bytes(sig)
        subprocess.run(["openssl", "pkeyutl", "-verify", "-pubin", "-keyform", "DER",
                        "-inkey", str(p / "pub.der"), "-rawin", "-in", str(p / "payload"),
                        "-sigfile", str(p / "sig")], check=True, stdout=subprocess.DEVNULL)
    m = json.loads(payload)
    if m.get("schema") != 1 or m.get("app") != "com.shiftpay.shiftpay_pro":
        raise ValueError("Unexpected release schema or app")
    return m

def validate_pair(cfg, primary, mirror):
    version, build = cfg["version"], cfg["build"]
    if not re.fullmatch(r"(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})", version):
        raise ValueError("Invalid version")
    if type(build) is not int or not 1 <= build <= 2100000000:
        raise ValueError("Invalid build")
    url = cfg["mirror_feed"]
    u = urlsplit(url)
    if (u.scheme != "https" or u.username or u.password or u.port not in (None, 443)
            or u.query or u.fragment or not re.fullmatch(r"[a-z0-9-]+\.onrender\.com", u.hostname or "")
            or u.path != "/update-manifest.json"):
        raise ValueError("Unexpected configured static site")
    mirror_base = url.rsplit("/", 1)[0] + "/"
    for m in (primary, mirror):
        if m.get("version") != version or m.get("build") != build:
            raise ValueError("Unexpected release version")
        if not isinstance(m.get("notes"), str) or len(m["notes"]) > 2000:
            raise ValueError("Invalid release notes")
    if primary["notes"] != mirror["notes"]:
        raise ValueError("Release notes differ")
    names = {"android": f"ShiftPay-Pro-v{version}.apk",
             "windows": f"ShiftPay-Pro-Setup-v{version}.exe"}
    for platform, name in names.items():
        p, m = primary["assets"][platform], mirror["assets"][platform]
        if (p["url"] != f"{GITHUB_ROOT}v{version}/{name}" or m["url"] != mirror_base + name
                or p["sha256"] != m["sha256"] or p["bytes"] != m["bytes"]
                or not re.fullmatch(r"[0-9a-f]{64}", p["sha256"])
                or type(p["bytes"]) is not int or not 0 < p["bytes"] <= MAX_FILE):
            raise ValueError(f"Untrusted {platform} asset")
    return names

def download_verified(item, target):
    h, seen = hashlib.sha256(), 0
    with get(item["url"]) as resp, target.open("wb") as f:
        while chunk := resp.read(1024 * 1024):
            seen += len(chunk)
            if seen > item["bytes"]:
                raise ValueError("Release file exceeds signed size")
            f.write(chunk)
            h.update(chunk)
    if seen != item["bytes"] or h.hexdigest() != item["sha256"]:
        raise ValueError("Release file does not match signed checksum")

def write_index(out, version=None, names=None):
    if names:
        content = (f"<p>현재 배포 버전: {html.escape(version)}</p>"
                   f'<p><a href="{names["windows"]}">Windows 설치 파일</a></p>'
                   f'<p><a href="{names["android"]}">Android APK</a></p>'
                   "<p>승인된 기기에서만 설치하고 기존 앱을 삭제하지 마세요.</p>")
    else:
        content = "<p>배포 준비 중입니다. 아직 설치 파일이 공개되지 않았습니다.</p>"
    out.joinpath("index.html").write_text(
        '<!doctype html><html lang="ko"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<title>ShiftPay Pro · 업데이트</title><body><main><h1>ShiftPay Pro</h1>'
        + content + "</main></body></html>", encoding="utf-8")

def main():
    root = Path(__file__).resolve().parent
    cfg = json.loads((root / "release.json").read_text(encoding="utf-8"))["release"]
    # Output directory contains only the public update page, binaries and signed data.
    out = root / "public"
    if out.exists():
        # On a fresh Render build there is no previous output; clear a stale local output.
        import shutil
        shutil.rmtree(out)
    out.mkdir()
    if cfg is None:
        write_index(out)
        print("Static mirror ready for a verified release.")
        return
    tag = f"v{cfg['version']}"
    if not re.fullmatch(r"v\d+\.\d+\.\d+", tag):
        raise ValueError("Invalid version")
    primary_raw = get_small(GITHUB_ROOT + tag + "/update-manifest.json")
    mirror_raw = get_small(GITHUB_ROOT + tag + "/render-update-manifest.json")
    primary = verify_envelope(primary_raw, cfg["public_key"])
    mirror = verify_envelope(mirror_raw, cfg["public_key"])
    names = validate_pair(cfg, primary, mirror)
    for platform, name in names.items():
        download_verified(primary["assets"][platform], out / name)
        print(f"Verified {platform} static copy: {name}")
    # The signed update feed is placed only after both assets passed validation.
    (out / "update-manifest.json").write_bytes(mirror_raw)
    write_index(out, cfg["version"], names)
    print("Both checked installers and signed feed prepared for atomic static deployment.")

if __name__ == "__main__":
    main()
