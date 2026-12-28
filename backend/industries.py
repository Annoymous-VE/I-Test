"""Single source of truth for the target industries exposed in the UI and search pipeline."""

# Verified via GET https://api.theirstack.com/v0/catalog/industries
THEIRSTACK_EXCLUDED_INDUSTRY_IDS: list[int] = [
    104,  # Staffing and Recruiting
    137,  # Human Resources Services
    123,  # Outsourcing and Offshoring Consulting
    11,   # Business Consulting and Services
]

TARGET_INDUSTRIES: dict[str, dict] = {
    "saas_tech": {
        "label": "SaaS & Tech",
        "group": "Core",
        "note": "B2B SaaS, software products, dev tools, cloud & cyber platforms",
        "sub_niches": [
            "B2B SaaS software company",
            "developer tools software company",
            "cloud infrastructure software company",
            "cybersecurity software company",
            "workflow automation SaaS company",
            "data analytics software platform",
        ],
        "theirstack_industry_ids": [4, 6, 3100, 3101, 3130, 3099],
        "classifier_guidance": (
            "Accept independent B2B SaaS, software product, developer-tool, cloud, cybersecurity, "
            "or tech platform companies. Reject IT consulting, dev shops, agencies, and outsourcing firms."
        ),
    },
    "ecommerce": {
        "label": "E-commerce",
        "group": "Core",
        "note": "Online retail brands, DTC stores, and e-commerce software/platforms",
        "sub_niches": [
            "direct to consumer ecommerce brand",
            "online retail store brand",
            "ecommerce software platform",
            "B2B ecommerce technology company",
            "subscription ecommerce brand",
            "commerce enablement software company",
        ],
        "theirstack_industry_ids": [27, 6],
        "classifier_guidance": (
            "Accept real independent e-commerce / DTC brands and e-commerce software/SaaS companies. "
            "Reject freelancer marketplaces, job boards, marketing agencies, and giant retailers."
        ),
    },
    "healthtech": {
        "label": "Healthtech",
        "group": "Adjacent",
        "note": "Digital health, clinical software, medtech & healthcare SaaS platforms",
        "sub_niches": [
            "healthtech SaaS company",
            "digital health platform company",
            "healthcare software company",
            "clinical workflow software company",
            "medical device software company",
            "telehealth technology platform",
        ],
        "theirstack_industry_ids": [4, 6, 17, 14],
        "classifier_guidance": (
            "Accept ONLY healthtech, digital health, medtech, telehealth, or healthcare software/platform "
            "companies. Reject traditional hospitals, standalone clinics, dental practices, and staffing firms."
        ),
    },
    "fintech": {
        "label": "Fintech",
        "group": "Adjacent",
        "note": "Payments, embedded finance, treasury, tax & financial software platforms",
        "sub_niches": [
            "B2B fintech software company",
            "payments technology platform",
            "embedded finance software company",
            "financial compliance software company",
            "spend management SaaS company",
            "digital tax and accounting platform",
        ],
        "theirstack_industry_ids": [43, 4],
        "classifier_guidance": (
            "Accept independent fintech, payments, banking-tech, lending-tech, regtech, tax/accounting SaaS, "
            "and financial software platform companies. Reject traditional banks, accounting/audit practices, "
            "wealth advisory, and consulting firms."
        ),
    },
    "legaltech": {
        "label": "Legaltech",
        "group": "Adjacent",
        "note": "Contract lifecycle, legal ops, compliance & e-discovery software platforms",
        "sub_niches": [
            "legaltech software company",
            "contract management SaaS company",
            "legal operations platform",
            "compliance automation software company",
            "e-discovery software company",
            "intellectual property software platform",
        ],
        "theirstack_industry_ids": [4, 6, 10],
        "classifier_guidance": (
            "Accept ONLY legaltech, contract management, legal ops, compliance automation, or e-discovery "
            "software/platform companies. Reject traditional law firms, legal practices, and legal staffing firms."
        ),
    },
}

DEFAULT_INDUSTRY = "saas_tech"


def get_industry_config(industry_key: str) -> dict | None:
    """Return the target industry config for a key, or None if custom/unknown."""
    return TARGET_INDUSTRIES.get((industry_key or "").strip().lower())


def get_industry_options() -> list[dict]:
    """Return API/UI-ready list of only the approved target industries."""
    return [
        {
            "key": key,
            "label": cfg["label"],
            "group": cfg["group"],
            "note": cfg["note"],
        }
        for key, cfg in TARGET_INDUSTRIES.items()
    ]
