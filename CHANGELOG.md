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

### Robusthed (gennemgået før første udgivelse)

- En backup, der begynder midt i opstarten, kan ikke længere få arkivet åbnet eller skrevet;
  opstarten prøves igen bagefter. Lange backups respekteres, så længe Home Assistants
  backup-manager melder dem i gang; ellers genoptages arbejdet efter 30 minutter.
- Uventede fejl stopper ikke længere baggrundsjobbene; de logges og prøves igen med stigende
  ventetid.
- Låst arkiv, fuld disk og I/O-fejl ved åbning giver automatisk genforsøg i stedet for fejl.
- Mislykkede import-, opdagelses- og probe-job venter 1, 2, 4 … højst 24 timer; en måned, der
  ikke kan læses, springes over og fjernes fra listen, når den senere er læst.
- En fuld kontrol med ulæselige måneder registreres ikke som gennemført; dens job slettes ikke,
  mens den kører.
- Knappen og tjenesten til fuld kontrol er kun for administratorer og automatiseringer.
- Månedsinput accepterer årene 2000–2099 med almindelige cifre; tidsstempler, der ikke kan
  omregnes til lokal tid, regnes som ukendte,
  og ladninger før år 2000 forlænger ikke månedslisten.
- Datakvalitetsproblemer gør en måned mindst *Foreløbig*; ukendt status regnes som ikke afsluttet.
- CSV-felter neutraliseres også mod formler inde i feltet.
- Opstarten venter højst 20 sekunder på Monta; en afbrudt synkronisering fortsætter straks
  derefter i baggrunden i stedet for ved næste interval.
