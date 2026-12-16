"""Latency probes for the public location catalog and browser ping tests."""

from dataclasses import dataclass

from app.models.instance import EnabledLocation


# Static mapping: Vultr provider region → Looking Glass hostname slug
VULTR_PING_SLUGS = {
    "scl": "scl-cl",     "icn": "sel-kor",    "jnb": "jnb-za",
    "blr": "blr-in",     "del": "del-in",     "bom": "bom-in",
    "tlv": "tlv-il",     "itm": "osk-jp",     "nrt": "hnd-jp",
    "sgp": "sgp",        "mel": "mel-au",     "syd": "syd-au",
    "ams": "ams-nl",     "fra": "fra-de",     "lhr": "lon-gb",
    "man": "man-uk",     "mad": "mad-es",     "cdg": "par-fr",
    "sto": "sto-se",     "waw": "waw-pl",     "atl": "ga-us",
    "ord": "il-us",      "dfw": "tx-us",      "lax": "lax-ca-us",
    "mia": "fl-us",      "ewr": "nj-us",      "sea": "wa-us",
    "sjc": "sjo-ca-us",  "yto": "tor-ca",     "mex": "mex-mx",
    "hnl": "hon-hi-us",
    "sao": "sao-br",
}

# Static mapping: Gcore region ID → speedtest hostname prefix
# URLs: https://{prefix}-speedtest.tools.gcore.com/speedtest-backend/empty.php
GCORE_PING_SLUGS = {
    "26": "am3",        # Amsterdam
    "180": "fr5",       # Frankfurt
    "104": "thn2",      # London
    "196": "thn2",      # London-2
    "100": "pa5",       # Paris
    "80": "wa2",        # Warsaw
    "18": "sg1",        # Singapore
    "30": "cc1",        # Tokyo
    "46": "kal",        # Almaty
    "50": "tii",        # Istanbul
    "64": "hk2",        # Hong Kong
    "68": "min4",       # Chicago → Minneapolis (nearest)
    "84": "jp1",        # Johannesburg
    "88": "sy4",        # Sydney
    "92": "sp3",        # São Paulo
    "108": "ww",        # Mumbai
    "116": "eti",       # Dubai
    "124": "sp3",       # São Paulo-2
    "128": "speedtest-dta",  # Baku (unique hostname format)
    "140": "kx",        # Incheon / Seoul
    "14": "ny2",        # Manassas → New York (nearest)
    "34": "la2",        # Santa Clara → Los Angeles (nearest)
}


# Gcore regions whose speedtest server is in a nearby city, not the same city.
GCORE_APPROXIMATE_REGIONS = {"68", "14", "34"}  # Chicago, Manassas, Santa Clara


@dataclass(frozen=True)
class LocationProbe:
    url: str
    approximate: bool = False


def resolve_location_probe(location: EnabledLocation) -> LocationProbe | None:
    """Prefer a configured probe over a provider's default or nearby city."""
    if location.ping_url:
        return LocationProbe(location.ping_url)

    region = location.provider_region
    if not region:
        return None
    if location.provider == "vultr":
        slug = VULTR_PING_SLUGS.get(region)
        if slug:
            return LocationProbe(f"https://{slug}-ping.vultr.com/p")
    elif location.provider == "gcore":
        prefix = GCORE_PING_SLUGS.get(region)
        if prefix:
            if prefix == "speedtest-dta":
                return LocationProbe("https://speedtest-dta.gcore.com/speedtest-backend/empty.php")
            return LocationProbe(
                f"https://{prefix}-speedtest.tools.gcore.com/speedtest-backend/empty.php",
                approximate=region in GCORE_APPROXIMATE_REGIONS,
            )
    return None
