"""Discover the x64 Malicious Software Removal Tool in Microsoft Update Catalog."""

import base64
import json
import re
from contextlib import closing
from http.client import HTTPSConnection
from urllib.parse import urlencode
from uuid import UUID

from bs4 import BeautifulSoup

TITLE = re.compile(
    r"Windows Malicious Software Removal Tool x64 - v(\d+)\.(\d+) \(KB890830\)"
)
PACKAGE = re.compile(
    r"https://catalog\.s\.download\.windowsupdate\.com"
    r"(/[cd]/msdownload/update/software/uprl/\d{4}/\d{2}/windows-kb890830-x64-v(\d+)\.(\d+)_[0-9a-f]{40}\.exe)"
)


def _page(path, body=None):
    with closing(
        HTTPSConnection("www.catalog.update.microsoft.com", timeout=15)
    ) as conn:
        headers = {"Content-Type": "application/x-www-form-urlencoded"} if body else {}
        conn.request("POST" if body else "GET", path, body, headers)
        with conn.getresponse() as response:
            if response.status != 200:
                raise ValueError(f"Catalog HTTP {response.status}")
            return response.read(2**20).decode("utf-8")


def _releases(html):
    for row in BeautifulSoup(html, "html.parser").select("tr[id]"):
        link = row.select_one("a[id$='_link']")
        if not link or "Windows 11" not in row.get_text():
            continue
        match = TITLE.fullmatch(link.get_text(strip=True))
        if match:
            identifier = str(UUID(link["id"].removesuffix("_link")))
            field = row.find(id=identifier + "_originalSize")
            if not field:
                raise ValueError("Missing catalog payload size")
            size = int(field.get_text())
            yield tuple(map(int, match.groups())), identifier, size


def msrt():
    version, identifier, size = max(_releases(_page("/Search.aspx?q=KB890830+x64")))
    entry = {"uidInfo": identifier, "updateID": identifier, "size": 0, "languages": ""}
    dialog = _page(
        "/DownloadDialog.aspx", urlencode({"updateIDs": json.dumps([entry])})
    )
    fields = dict(
        re.findall(
            r"downloadInformation\[0\]\.files\[0\]\.(url|sha256)\s*=\s*'([^']+)'",
            dialog,
        )
    )
    match = PACKAGE.fullmatch(fields.get("url", ""))
    digest = base64.b64decode(fields.get("sha256", ""), validate=True)
    if (
        not match
        or tuple(map(int, match.groups()[1:])) != version
        or len(digest) != 32
        or size <= 0
    ):
        raise ValueError("Invalid MSRT catalog entry")
    return ("download.windowsupdate.com", match[1], size), digest.hex()
