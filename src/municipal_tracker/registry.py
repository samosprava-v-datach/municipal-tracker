from __future__ import annotations

from .models import Jurisdiction

JURISDICTIONS: dict[str, Jurisdiction] = {
    "trnava": Jurisdiction(
        slug="trnava",
        name="Trnava",
        body_name="Mestské zastupiteľstvo mesta Trnava",
        level="city",
        okres="Trnava",
        kraj="Trnavský kraj",
        official_portal_url="https://www.trnava.sk/zasadnutia/msz",
        group_label="Volebný obvod",
        status="active",
    ),
    "ttsk": Jurisdiction(
        slug="ttsk",
        name="Trnavský samosprávny kraj (VÚC)",
        body_name="Zastupiteľstvo Trnavského samosprávneho kraja",
        level="region",
        okres=None,
        kraj="Trnavský kraj",
        official_portal_url="https://osam.trnava-vuc.sk/eSluzby/zastupitelstvo/#sk/view-zastupitelstvo-zasadnutia",
        group_label="Volebný obvod (okres)",
        status="active",
    ),
    "bratislava": Jurisdiction(
        slug="bratislava",
        name="Bratislava",
        body_name="Mestské zastupiteľstvo hlavného mesta SR Bratislavy",
        level="city",
        okres="Bratislava",
        kraj="Bratislavský kraj",
        official_portal_url="https://zastupitelstvo.bratislava.sk/zasadnutia/",
        group_label="Poslanecký klub",
        status="active",
    ),
    "bsk": Jurisdiction(
        slug="bsk",
        name="Bratislavský samosprávny kraj (VÚC)",
        body_name="Zastupiteľstvo Bratislavského samosprávneho kraja",
        level="region",
        okres=None,
        kraj="Bratislavský kraj",
        official_portal_url="https://zastupitelstvo.bratislavskykraj.sk/zastupitelstvo/",
        group_label="Volebný obvod",
        status="active",
    ),
    "kosice": Jurisdiction(
        slug="kosice",
        name="Košice",
        body_name="Mestské zastupiteľstvo v Košiciach",
        level="city",
        okres="Košice",
        kraj="Košický kraj",
        official_portal_url="https://opendata.kosice.sk/",
        group_label="Poslanecký klub",
        status="active",
    ),
    "trencin": Jurisdiction(
        slug="trencin",
        name="Trenčín",
        body_name="Mestské zastupiteľstvo v Trenčíne",
        level="city",
        okres="Trenčín",
        kraj="Trenčiansky kraj",
        official_portal_url="https://trencin.sk/samosprava/mestske-zastupitelstvo/zasadnutia-zastupitelstva/",
        group_label="Poslanecký klub",
        status="active",
    ),
    "nitra": Jurisdiction(
        slug="nitra",
        name="Nitra",
        body_name="Mestské zastupiteľstvo v Nitre",
        level="city",
        okres="Nitra",
        kraj="Nitriansky kraj",
        official_portal_url="https://nitra.sk/mestske-zastupitelstvo-2026-2030/",
        group_label="Poslanecký klub",
        status="active",
    ),
    "zilina": Jurisdiction(
        slug="zilina",
        name="Žilina",
        body_name="Mestské zastupiteľstvo v Žiline",
        level="city",
        okres="Žilina",
        kraj="Žilinský kraj",
        official_portal_url="https://zilina.sk/mesto-zilina/sprava-mesta/volene-organy/poslanci/mestske-zastupitelstvo/",
        group_label="Poslanecký klub",
        status="active",
    ),
    "banska-bystrica": Jurisdiction(
        slug="banska-bystrica",
        name="Banská Bystrica",
        body_name="Mestské zastupiteľstvo v Banskej Bystrici",
        level="city",
        okres="Banská Bystrica",
        kraj="Banskobystrický kraj",
        official_portal_url="https://egov.banskabystrica.sk/Default.aspx?NavigationState=261:0:&F144112005=1",
        group_label="Poslanecký klub",
        status="active",
    ),
    "presov": Jurisdiction(
        slug="presov",
        name="Prešov",
        body_name="Mestské zastupiteľstvo v Prešove",
        level="city",
        okres="Prešov",
        kraj="Prešovský kraj",
        official_portal_url="https://presov.digitalnemesto.sk/zastupitelstvo/#mesto-presov/sk/view-zastupitelstvo-zasadnutia",
        group_label="Poslanecký klub",
        status="active",
    ),
}


def get_jurisdiction(slug: str) -> Jurisdiction:
    if slug not in JURISDICTIONS:
        available = ", ".join(sorted(JURISDICTIONS))
        raise KeyError(f"Unknown jurisdiction '{slug}'. Available: {available}")
    return JURISDICTIONS[slug]


def active_jurisdictions() -> list[Jurisdiction]:
    return [j for j in JURISDICTIONS.values() if j.status == "active"]


def all_jurisdictions() -> list[Jurisdiction]:
    return list(JURISDICTIONS.values())
