"""Role profiles and validated runtime limits."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

BROWSER = "astrbot_plugin_browserkit"
SCHEMA = json.loads(
    Path(__file__).with_name("_conf_schema.json").read_text(encoding="utf-8")
)


def digest(*items):
    return hashlib.sha256(json.dumps(items, ensure_ascii=False).encode()).hexdigest()


@dataclass(frozen=True)
class Profile:
    name: str
    provider: str
    web: bool
    description: str
    instructions: str
    restricted: bool
    browser: bool
    plugins: tuple[str, ...]
    tools: tuple[str, ...]
    developer: bool
    shell: str
    browser_search: bool = False
    github: bool = False


def entries(value):
    if not isinstance(value, list) or any(not clean(v) for v in value):
        return None
    return tuple(dict.fromkeys(clean(v) for v in value))


def clean(value):
    return value.strip() if isinstance(value, str) else ""


class Settings:
    def __init__(self, config):
        self.english = config.get("language") == "English"
        self.enabled = config.get("enabled", True) is True
        self.local_inputs = config.get("local_inputs", False) is True
        self.remember_uploads = config.get("remember_uploads", True) is True
        self.messaging = config.get("messaging", True) is True
        self.routing = config.get("web_routing", "prefer")
        self.browser_routing = config.get("browser_routing", "delegated")
        self.numbers = {}
        for name, spec in SCHEMA.items():
            if spec["type"] != "int":
                continue
            value = config.get(name, spec["default"])
            if type(value) is not int:
                value = spec["default"]
            slider = spec["slider"]
            self.numbers[name] = max(slider["min"], min(value, slider["max"]))
        self.profiles = {}
        self.issues = []
        rows = config.get("agents", [])
        if not isinstance(rows, list):
            rows = []
        active = [
            r for r in rows if isinstance(r, dict) and r.get("enabled", True) is True
        ]
        counts = Counter(clean(r.get("alias")).casefold() for r in active)
        for i, r in enumerate(active, 1):
            name = clean(r.get("alias"))
            provider = clean(r.get("provider_id"))
            role = r.get("__template_key") or r.get("template")
            plugins = entries(
                r.get("allowed_plugins", [BROWSER] if role == "browser" else [])
            )
            if role == "research":
                plugins = ()
            if role == "browser" and plugins == ():
                plugins = (BROWSER,)
            tools = () if role == "research" else entries(r.get("allowed_tools", []))
            if (
                plugins is None
                or tools is None
                or (role == "browser" and BROWSER not in plugins)
                or not re.fullmatch(r"[\w-]{1,32}", name)
                or counts[name.casefold()] != 1
                or not provider
                or role not in ("analyst", "research", "browser", "developer")
            ):
                self.issues.append(i)
                continue
            self.profiles[name.casefold()] = Profile(
                name,
                provider,
                role == "research",
                " ".join(clean(r.get("description")).split())[:180],
                clean(r.get("instructions"))[:4000],
                r.get("admin_only", role == "developer") is not False,
                role == "browser",
                plugins,
                tools,
                role == "developer",
                "auto" if r.get("workspace_shell", "auto") == "auto" else "portable",
                role == "browser" and r.get("browser_search", True) is True,
                role == "developer" and r.get("github_import", True) is True,
            )

    def __getitem__(self, key):
        return self.numbers[key]

    def tr(self, zh, en):
        return en if self.english else zh
