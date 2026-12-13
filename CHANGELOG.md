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
  backup-manager melder dem i gang (med en advarsel i loggen); ellers genoptages arbejdet efter
  30 minutter, og under alle omstændigheder efter 6 timer. En ny backup, der begynder i samme
  øjeblik, som en gammel pause udløber, ophæves ikke af den gamle.
- Uventede fejl stopper ikke længere baggrundsjobbene; de logges og prøves igen med stigende
  ventetid.
- Låst arkiv, fuld disk og I/O-fejl ved åbning giver automatisk genforsøg i stedet for fejl.
- Mislykkede import-, opdagelses- og probe-job venter 1, 2, 4 … højst 24 timer; en måned, der
  ikke kan læses, springes over og fjernes fra listen, når den senere er læst.
- En fuld kontrol med ulæselige måneder registreres ikke som gennemført; dens job slettes ikke,
  mens den kører.
- Knappen og tjenesten til fuld kontrol er kun for administratorer og automatiseringer.
- Månedsinput accepterer årene 2000–2099 med almindelige cifre. Tidsstempler før 2. januar
  2000 eller fra 31. december 2099 (UTC), fx `1970-01-01`, regnes som ukendte, så ladningen
  henføres efter starttid og
  markeres i stedet for at forsvinde. Ladninger, der ikke kan placeres i nogen måned, tælles og
  vises som advarsel.
- En ladning, hvis id ikke er et almindeligt heltal (andre tegn end cifrene 0–9 eller uden for
  64-bit-området), stopper ikke længere synkroniseringen og blokerer ikke månedens øvrige
  ladninger. Den tælles med i sidekontrollen, gør alle måneder, ladningen kan afregnes i
  (fra oprettelsesmåneden eller en tidligere afregningsmåned til den seneste mulige), *Foreløbige*
  med en bemærkning, logges som advarsel og forhindrer, at ladninger markeres som manglende i
  den gennemgang. Kun en gennemgang af hele måneden (eller den løbende måned frem til nu) kan
  nulstille optællingen. Ældre oprettelsesmåneder med sådanne ladninger læses igen dagligt.
  Importen afslutter ikke ud fra sådanne ladninger alene: mangler kun de i Montas total, spørger
  den Monta (én forespørgsel), om der findes ældre ladninger. Arkivet får skemaversion 3
  (automatisk migrering med kopi; også udviklingsudgaver af skemaversion 2 opgraderes, og
  optællinger uden kendte tidspunkter regnes som åbne og læses igen).
- Datakvalitetsproblemer gør en måned mindst *Foreløbig*; ukendt status regnes som ikke afsluttet.
- CSV-felter neutraliseres også mod formler inde i feltet.
- Opstarten venter højst 20 sekunder på Monta; en afbrudt synkronisering fortsætter straks
  derefter i baggrunden i stedet for ved næste interval, uden at Home Assistants opstart venter
  på den.
- En synkronisering, der lige var endt med en netværks- eller API-fejl, logges ikke som fejl
  ved unload; kun uventede fejl gør.
