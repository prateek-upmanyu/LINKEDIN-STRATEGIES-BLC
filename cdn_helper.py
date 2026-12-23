import os
import time
import base64
import logging
import requests
from datetime import datetime, timezone

logger = logging.getLogger("blc_cdn_helper")

FREEIMAGE_API_KEY = "6d207e02198a847aa98d0a2a901485a5"
CDN_REPO = "prateek-upmanyu/blc-media-cdn"


def verify_image_url(url, timeout=10.0):
    """Verify that a hosted image URL is publicly reachable and serves an image."""
    try:
        r = requests.head(url, allow_redirects=True, timeout=timeout)
        if r.status_code == 405:
            r = requests.get(url, stream=True, allow_redirects=True, timeout=timeout)
            r.close()
        if r.status_code == 200:
            ctype = (r.headers.get("Content-Type") or "").lower()
            if ctype.startswith("image/") or "octet-stream" in ctype:
                return True
            logger.warning(f"URL {url} returned non-image Content-Type: {ctype}")
            return False
        logger.warning(f"URL verification failed for {url}: HTTP {r.status_code}")
        return False
    except Exception as e:
        logger.warning(f"URL verification exception for {url}: {e}")
        return False


def upload_to_github_cdn(image_path, prefix="card"):
    """Upload image to public GitHub CDN repo and return its raw download URL."""
    token = os.getenv("CDN_GH_TOKEN", "").strip()
    if not token:
        return None

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    ext = os.path.splitext(image_path)[1] or ".jpg"
    remote_path = f"cards/{prefix}_{ts}{ext}"
    api_url = f"https://api.github.com/repos/{CDN_REPO}/contents/{remote_path}"

    with open(image_path, "rb") as f:
        b64_content = base64.b64encode(f.read()).decode("ascii")

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    payload = {
        "message": f"cdn: upload {prefix}_{ts}{ext}",
        "content": b64_content,
    }

    r = None
    for attempt in range(1, 4):
        r = requests.put(api_url, headers=headers, json=payload, timeout=30.0)
        if r.status_code in (200, 201):
            download_url = r.json().get("content", {}).get("download_url")
            if download_url and verify_image_url(download_url):
                logger.info(f"CDN Upload success (GitHub Raw CDN): {download_url}")
                return download_url
        elif r.status_code == 409 and attempt < 3:
            logger.warning(f"GitHub Raw CDN 409 conflict (attempt {attempt}), retrying...")
            time.sleep(2 * attempt)
            continue
        else:
            logger.warning(f"GitHub Raw CDN returned {r.status_code}: {r.text[:150]}")
            break
    return None


def upload_image_to_cdn(image_path, prefix="card", retries=2):
    """Upload image to reliable CDN with verification and multi-provider fallback."""
    # Primary: GitHub Raw CDN (zero-404, zero-Cloudflare-block)
    try:
        gh_url = upload_to_github_cdn(image_path, prefix=prefix)
        if gh_url:
            return gh_url
    except Exception as e:
        logger.warning(f"GitHub Raw CDN exception: {e}")

    ua_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }

    for attempt in range(1, retries + 1):
        # Fallback 1: Catbox.moe
        try:
            with open(image_path, "rb") as f:
                r_cat = requests.post(
                    "https://catbox.moe/user/api.php",
                    data={"reqtype": "fileupload"},
                    files={"fileToUpload": (os.path.basename(image_path), f, "image/jpeg")},
                    timeout=(10.0, 30.0),
                )
                if r_cat.status_code == 200 and r_cat.text.strip().startswith("http"):
                    image_url = r_cat.text.strip()
                    if verify_image_url(image_url):
                        logger.info(f"CDN Upload success (Catbox, attempt {attempt}): {image_url}")
                        return image_url
                else:
                    logger.warning(f"Catbox attempt {attempt} returned {r_cat.status_code}: {r_cat.text[:100]}")
        except Exception as e:
            logger.warning(f"Catbox attempt {attempt} exception: {e}")

        # Fallback 2: Uguu.se
        try:
            with open(image_path, "rb") as f:
                r_uguu = requests.post(
                    "https://uguu.se/upload",
                    files={"files[]": (os.path.basename(image_path), f, "image/jpeg")},
                    headers=ua_headers,
                    timeout=(10.0, 30.0),
                )
                if r_uguu.status_code == 200:
                    files = r_uguu.json().get("files", [])
                    if files and files[0].get("url"):
                        image_url = files[0]["url"]
                        if verify_image_url(image_url):
                            logger.info(f"CDN Upload success (Uguu, attempt {attempt}): {image_url}")
                            return image_url
                else:
                    logger.warning(f"Uguu attempt {attempt} returned {r_uguu.status_code}: {r_uguu.text[:100]}")
        except Exception as e:
            logger.warning(f"Uguu attempt {attempt} exception: {e}")

        # Fallback 3: FreeImage.host
        try:
            with open(image_path, "rb") as f:
                r_free = requests.post(
                    "https://freeimage.host/api/1/upload",
                    data={"key": FREEIMAGE_API_KEY, "action": "upload"},
                    files={"source": (os.path.basename(image_path), f, "image/jpeg")},
                    headers=ua_headers,
                    timeout=(10.0, 30.0),
                )
                if r_free.status_code == 200:
                    image_url = r_free.json().get("image", {}).get("url")
                    if image_url and verify_image_url(image_url):
                        logger.info(f"CDN Upload success (FreeImage, attempt {attempt}): {image_url}")
                        return image_url
                else:
                    logger.warning(f"FreeImage attempt {attempt} returned {r_free.status_code}: {r_free.text[:100]}")
        except Exception as e:
            logger.warning(f"FreeImage attempt {attempt} exception: {e}")

        if attempt < retries:
            time.sleep(3)

    raise RuntimeError("All CDN upload providers failed or returned unreachable URLs.")


def buffer_graphql_request(token, query, variables=None, timeout=45.0, retries=2):
    """Execute a Buffer GraphQL request with extended timeout and transient-error retries."""
    url = "https://api.buffer.com"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    payload = {"query": query}
    if variables is not None:
        payload["variables"] = variables

    last_err = None
    for attempt in range(1, retries + 2):
        try:
            res = requests.post(url, headers=headers, json=payload, timeout=timeout)
            res.raise_for_status()
            return res.json()
        except requests.exceptions.RequestException as e:
            last_err = e
            logger.warning(f"Buffer GraphQL attempt {attempt} failed: {e}")
            if attempt <= retries:
                time.sleep(4 * attempt)
    raise last_err
