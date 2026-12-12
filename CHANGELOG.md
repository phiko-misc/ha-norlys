# Ændringslog

Formatet følger [Keep a Changelog](https://keepachangelog.com/da/1.1.0/), og versionerne
følger [Semantic Versioning](https://semver.org/lang/da/).

## [0.1.0] – ikke udgivet

Første version.

### Tilføjet

- Opsætning, genautentificering, omkonfiguration og indstillinger i brugerfladen (dansk og
  engelsk).
- Klient til det dokumenterede Monta Public API med tokenrotation, eget forespørgselsbudget og
  håndtering af 429/`Retry-After`.
- Lokalt SQLite-arkiv pr. Monta-konto med versioneret skema, revisioner, revisionslog og
  genoptagelig import, løbende vindue, kontrol af åbne ladninger og fuld kontrol.
- Budgetmodel med `Decimal`: abonnementsvilkår med gyldighedsperioder, energitillæg pr. måned
  (Offentliggjort/Budgetskøn), kronologisk pakkefordeling, gebyrer og faktura angivet manuelt.
- Sensorer for indeværende og forrige måned, diagnostiske sensorer og en knap til fuld kontrol.
- Historikpanel i sidebaren, sikker CSV-eksport og langtidsstatistik.
- Diagnostik uden hemmeligheder, tokens, konto-id'er eller ladesteder; backup-understøttelse.
- Offline tests og GitHub Actions (HACS, hassfest, pytest).
