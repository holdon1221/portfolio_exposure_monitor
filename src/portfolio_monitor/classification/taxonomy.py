from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

SECTORS = (
    "Information Technology", "Health Care", "Financials", "Communication Services", "Consumer Discretionary",
    "Consumer Staples", "Industrials", "Energy", "Materials", "Utilities", "Real Estate",
)
DEFAULT_PATH = Path(__file__).with_name("taxonomy.json")


class TaxonomyError(ValueError):
    pass


@dataclass(frozen=True)
class Taxonomy:
    version: str
    paths: dict[str, tuple[str, str, str, str]]
    themes: dict[str, tuple[str, ...]]

    def path(self, sub_industry: str) -> tuple[str | None, ...]:
        if " > " in sub_industry or sub_industry in SECTORS:
            return self.prefix(tuple(sub_industry.split(" > ")))
        try:
            return self.paths[sub_industry]
        except KeyError:
            raise TaxonomyError(f"unknown sub-industry {sub_industry!r} in {self.version}") from None

    def prefix(self, levels: tuple[str, ...]) -> tuple[str | None, ...]:
        if not 1 <= len(levels) <= 3 or not any(p[:len(levels)] == levels for p in self.paths.values()):
            raise TaxonomyError(f"unknown taxonomy prefix {levels!r} in {self.version}")
        return levels + (None,) * (4 - len(levels))


def load_taxonomy(path: Path = DEFAULT_PATH) -> Taxonomy:
    data = json.loads(path.read_text(encoding="utf-8"))
    sectors = data.get("sectors", {})
    if tuple(sectors) != SECTORS:
        raise TaxonomyError("taxonomy must list exactly the eleven PRD sectors in order")
    paths: dict[str, tuple[str, str, str, str]] = {}
    for sector, groups in sectors.items():
        for group, industries in groups.items():
            for industry, subs in industries.items():
                if not subs:
                    raise TaxonomyError(f"industry without sub-industries: {industry}")
                for sub in subs:
                    if sub in paths:
                        raise TaxonomyError(f"duplicate sub-industry {sub!r}")
                    paths[sub] = (sector, group, industry, sub)
    themes: dict[str, list[str]] = {}
    for theme, subs in data.get("themes", {}).items():
        for sub in subs:
            if sub not in paths:
                raise TaxonomyError(f"theme {theme!r} references unknown sub-industry {sub!r}")
            themes.setdefault(sub, []).append(theme)
    return Taxonomy(str(data["version"]), paths, {k: tuple(sorted(v)) for k, v in themes.items()})
