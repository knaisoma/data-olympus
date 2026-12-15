"""Shared Data Olympus browser layout. Feature routes own access checks and actions."""
from __future__ import annotations

import base64
import hashlib
import re
from dataclasses import dataclass
from functools import cache
from html import escape
from importlib.resources import files
from typing import TYPE_CHECKING

from starlette.responses import RedirectResponse, Response

if TYPE_CHECKING:
    from fastmcp import FastMCP
    from starlette.requests import Request

HOME = "/ui/"
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
    "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
    # A no-referrer document sends Origin: null on form submissions.
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}
BRAND = ('<strong class="brand"><svg aria-hidden="true" viewBox="0 0 32 32">'
         '<path fill="#94acff" d="M1 10 16 1l15 9v4L16 6 1 14z"/>'
         '<path fill="currentColor" d="M4 16l5-3v13l-5 3zm9-5 3-2 3 2v17h-6zm10 2 5 3v13l-5-3z"/>'
         '</svg>Data Olympus</strong>')


@dataclass(frozen=True)
class Section:
    """An enabled feature and its canonical, server-defined entry point."""

    name: str
    root: str

    def __post_init__(self) -> None:
        if not re.fullmatch(r"/(?:[a-zA-Z0-9_-]+/)+", self.root) or self.root == HOME:
            raise ValueError("A UI section needs an absolute local path")


@dataclass(frozen=True)
class Link:
    label: str
    href: str
    icon: str
    current: bool = False


@cache
def _css() -> bytes:
    return files(__package__).joinpath("shell.css").read_bytes()


def sri(asset: bytes) -> str:
    return "sha384-" + base64.b64encode(hashlib.sha384(asset).digest()).decode()


def _page(title: str, main: str, assets: str = "") -> str:
    return ('<!doctype html><html lang="en"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>{escape(title)} · Data Olympus</title>'
            f'<link rel="stylesheet" href="{HOME}shell.css" integrity="{sri(_css())}">'
            f'{assets}<body>{main}</body></html>')


def prompt(title: str, body: str) -> str:
    """Standalone sign-in and error screens do not load a feature's scripts."""
    return _page(title, f'<main class="login">{BRAND}<h1>{escape(title)}</h1>{body}</main>')


class Shell:
    """One per server. Register enabled sections in landing order before mounting."""

    def __init__(self) -> None:
        self.sections: list[Section] = []

    def mount(self, app: FastMCP) -> None:
        if not self.sections:
            return

        @app.custom_route(HOME, methods=["GET"])
        async def ui_home(_request: Request) -> Response:
            return RedirectResponse(self.sections[0].root, status_code=303, headers=HEADERS)

        @app.custom_route(HOME + "shell.css", methods=["GET"])
        async def ui_style(_request: Request) -> Response:
            return Response(_css(), media_type="text/css", headers=HEADERS)

    def workspace(self, section: Section, title: str, *, links: list[Link], user: str,
                  content: str, account: str = "", toolbar: str = "", assets: str = "") -> str:
        """HTML slots and icons come from trusted renderers. Escape labels and URLs here."""
        groups = ""
        for feature in self.sections:
            name = escape(feature.name)
            root = escape(feature.root)
            if feature != section:
                groups += f'<a class="section-link" href="{root}">{name}</a>'
                continue
            items = ""
            for item in links:
                current = ' aria-current="page"' if item.current else ""
                items += (f'<a href="{escape(item.href)}"{current}>{item.icon}'
                          f'{escape(item.label)}</a>')
            groups += (f'<div role="group" aria-label="{name}">'
                       f'<a class="section-link selected" href="{root}">{name}</a>'
                       f'<div class="pages">{items}</div></div>')
        layout = (f'<div class="shell"><nav aria-label="Data Olympus">'
                  f'<a class="home" href="{HOME}">{BRAND}</a>'
                  '<input id="menu" type="checkbox" aria-controls="sections">'
                  '<label for="menu"><svg aria-hidden="true" viewBox="0 0 24 24">'
                  '<path stroke="currentColor" stroke-width="2" d="M3 5h18M3 12h18M3 19h18"/>'
                  '</svg>Menu</label>'
                  f'<div id="sections">{groups}</div>'
                  f'<footer><span class="avatar">{escape(user[:2].upper())}</span>'
                  f'<div>{escape(user)}{account}</div></footer></nav><main>'
                  f'<header><div class="trail"><a href="{HOME}">Data Olympus</a>'
                  f'<span aria-hidden="true">/</span><a href="{escape(section.root)}">'
                  f'{escape(section.name)}</a></div>{toolbar}</header>'
                  f'{content}</main></div>')
        return _page(f"{title} · {section.name}", layout, assets)
