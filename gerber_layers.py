"""Resolve Gerber layers from Ucamco file attributes before filename guesses."""

import re
from dataclasses import dataclass
from pathlib import Path

_SUFFIXES = {
    ".gbr", ".ger", ".gba", ".gbl", ".gbs", ".gbo", ".gtl", ".gts", ".gto",
    ".gtp", ".gbp", ".gm1", ".g2", ".g3", ".gko",
}
_ATTR = re.compile(rb"(?:%|G04\s+#@!\s*)TF\.(FileFunction|FilePolarity),([^*%]*)\*")
_ROLES = {
    b"Profile,NP": "outline",
    b"Profile,P": "outline",
    b"Soldermask,Top": "top mask",
    b"Soldermask,Bot": "bottom mask",
    b"Legend,Top": "top silk",
    b"Legend,Bot": "bottom silk",
}


@dataclass
class LayerIndex:
    tagged: dict[str, Path]
    legacy: list[Path]
    has_attributes: bool


def find_layers(directory: Path) -> LayerIndex:
    """Resolve explicit roles before consulting legacy suffixes (Ucamco 2026.05)."""
    tagged: dict[str, Path] = {}
    legacy: list[Path] = []
    has_attributes = False
    for path in sorted(directory.rglob("*")):
        if path.suffix.lower() not in _SUFFIXES or not path.is_file():
            continue
        with path.open("rb") as stream:
            header = stream.read(65536)
        attrs: dict[bytes, bytes] = {}
        for key, value in _ATTR.findall(header):
            if key in attrs and attrs[key] != value:
                raise ValueError(f"{path.name}: conflicting {key.decode()} attributes")
            attrs[key] = value
        if b"FileFunction" not in attrs:
            legacy.append(path)
            continue
        has_attributes = True
        function = attrs[b"FileFunction"]
        role = _ROLES.get(function)
        if role is None:
            if function.split(b",")[0] in {b"Profile", b"Soldermask", b"Legend"}:
                raise ValueError(f"{path.name}: unsupported FileFunction {function!r}")
            continue  # e.g. paste is never a solder mask, even in a .gbs file
        if role in tagged:
            raise ValueError(f"Ambiguous {role}: {tagged[role].name}, {path.name}")
        expected = b"Negative" if role.endswith(" mask") else b"Positive"
        if attrs.get(b"FilePolarity", expected) != expected:
            raise ValueError(f"{path.name}: {role} requires FilePolarity,{expected.decode()}")
        tagged[role] = path
    return LayerIndex(tagged, legacy, has_attributes)
