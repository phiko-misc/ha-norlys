# Norlys Opladning – uofficiel Home Assistant-integration

> **Uofficiel.** Integrationen er ikke udviklet, godkendt eller supporteret af Norlys eller
> Monta. Den læser dine egne ladninger fra det **dokumenterede Monta Public API** og laver et
> **budgetskøn**. Fakturaen fra Norlys er altid afgørende.

Integrationen (domæne `norlys_public_charging`) er lavet til Norlys' abonnementer på offentlig
opladning (fx *Oplad Ude 15*). Den virker uden ladeboks derhjemme og uden andre integrationer.

![Historikpanelet – oversigt (testdata)](docs/images/panel-oversigt.png)

## Indhold

- [Hvad integrationen gør](#hvad-integrationen-gør)
- [Status: custom repository vs. HACS-katalog](#status-custom-repository-vs-hacs-katalog)
- [Krav](#krav)
- [Steder der skal tilpasses](#steder-der-skal-tilpasses)
- [Installation via HACS (custom repository)](#installation-via-hacs-custom-repository)
- [Opsætning i brugerfladen](#opsætning-i-brugerfladen)
- [Indstillinger](#indstillinger)
- [Enheder](#enheder)
- [Historikpanel og CSV-eksport](#historikpanel-og-csv-eksport)
- [Langtidsstatistik](#langtidsstatistik)
- [Synkronisering og API-forbrug](#synkronisering-og-api-forbrug)
- [Beregningsmodel og forbehold](#beregningsmodel-og-forbehold)
- [Opdatering](#opdatering)
- [Arkiv: placering, backup, gendannelse og fjernelse](#arkiv-placering-backup-gendannelse-og-fjernelse)
- [Migrering fra en gammel YAML-opsætning](#migrering-fra-en-gammel-yaml-opsætning)
- [Diagnostik og fejlsøgning](#diagnostik-og-fejlsøgning)
- [Privatliv og sikkerhed](#privatliv-og-sikkerhed)
- [Udvikling og tests](#udvikling-og-tests)

## Hvad integrationen gør

- Henter dine ladninger med `GET /charges` fra Monta Public API og gemmer dem i et lokalt,
  indekseret SQLite-arkiv. Arkivet er kilden til al historik.
- Beregner for hver kalendermåned: opladet energi, brugte og resterende pakke-kWh, overforbrug,
  beregnet pris for overforbrug, energitillæg, merudgift og et samlet skøn.
- Viser historikken i et panel i sidebaren med månedsvælger og sidedeling. Panelet følger med
  integrationen; der skal ikke installeres et ekstra kort.
- Eksporterer CSV gennem Home Assistants godkendte API. Der skrives ingen filer.
- Lægger timeværdier for energi og registreret pris i Home Assistants langtidsstatistik.
- Opretter ingen sensor pr. ladning. Sessionerne findes kun i arkivet og panelet.

## Status: custom repository vs. HACS-katalog

| | Status |
|---|---|
| **A. Klar som HACS custom repository** | **Ja.** Repositoryet har den struktur HACS kræver (`custom_components/norlys_public_charging/`, `manifest.json` med `version`, `hacs.json`, egne brand-ikoner i `brand/`). Det kan tilføjes som *Custom repository* af typen *Integration*. |
| **B. Optaget i HACS' standardkatalog** | **Nej.** Det kræver en separat ansøgning (pull request til `hacs/default`) og HACS-teamets godkendelse. Det er ikke gjort, og intet i dette repository påstår det. |

Optagelse i kataloget kræver blandt andet en GitHub-release, en beskrivelse og *topics* på
repositoryet og grøn HACS- og hassfest-validering. Se [hacs.xyz](https://hacs.xyz/docs/publish/).

## Krav

- Home Assistant **2026.3.0** eller nyere. Testene kører mod Home Assistant 2026.10.4.
- HACS 2.x til installation og opdatering.
- En Monta-konto med dine ladninger og en **Monta Public API-applikation** med scopet
  `charge-transactions`. Du skal bruge applikationens *Client ID* og *Client secret*.
- Et abonnement på offentlig opladning hos Norlys. Vilkårene indtastes i opsætningen.

## Steder der skal tilpasses

Repositoryet ligger på `https://github.com/phiko-misc/ha-norlys`. Hvis du forker eller omdøber
det, skal disse steder rettes:

| Fil | Felt | Nuværende værdi |
|---|---|---|
| `custom_components/norlys_public_charging/manifest.json` | `documentation` | `https://github.com/phiko-misc/ha-norlys` |
| `custom_components/norlys_public_charging/manifest.json` | `issue_tracker` | `https://github.com/phiko-misc/ha-norlys/issues` |
| `custom_components/norlys_public_charging/manifest.json` | `codeowners` | `["@phiko-misc"]` |
| `README.md` | installationstrinnet nedenfor | `https://github.com/phiko-misc/ha-norlys` |

Bemærk desuden:

- HACS installerer seneste **release**. Uden releases bruger HACS seneste commit på
  repositoryets **standardbranch**. Lige nu er standardbranchen udviklingsbranchen
  `claude/norlys-public-charging-integration-gke6od`. Flet den til `main`, sæt `main` som
  standard, og udgiv en release (fx tag `v0.1.0`), før du installerer til daglig brug.
- HACS-valideringen i `.github/workflows/validate.yml` kræver *topics* på GitHub-repositoryet
  (fx `home-assistant`, `hacs`, `home-assistant-integration`, `ev-charging`, `norlys`, `monta`).
  Tilføj dem under *About → Topics* på GitHub; ellers fejler HACS-tjekket `topics`.

## Installation via HACS (custom repository)

1. Åbn **HACS** i Home Assistant.
2. Vælg menuen **⋮** øverst til højre → **Custom repositories** (Brugerdefinerede repositories).
3. Indtast `https://github.com/phiko-misc/ha-norlys`, vælg typen **Integration**, og klik
   **Tilføj**.
4. Søg efter **Norlys Opladning** i HACS, åbn den, og klik **Download**. Vælg den nyeste version.
5. Genstart Home Assistant: **Indstillinger → System → Genstart**.
6. Gå til **Indstillinger → Enheder og tjenester → Tilføj integration**, og søg efter
   **Norlys Opladning**.

### Manuel installation (uden HACS)

Kopiér mappen `custom_components/norlys_public_charging` til `config/custom_components/` i din
Home Assistant, og genstart. Opdateringer skal så også kopieres manuelt.

## Opsætning i brugerfladen

Client ID og Client secret indtastes **kun lokalt i Home Assistant**. Læg dem aldrig i
repositoryet, i YAML, i issues eller i en chat.

### 1. Forbind Monta Public API

Hvis du ikke har en API-applikation endnu, så opret en i Monta til Public API (se Montas
dokumentation på [docs.public-api.monta.com](https://docs.public-api.monta.com)) og giv den
scopet `charge-transactions`.

Indtast **Client ID** og **Client secret**. Integrationen kontrollerer oplysningerne med tre
kald: login (`POST /auth/token`), konto-id (fra login-svaret eller `GET /auth/me`) og én
ladning (`GET /charges?page=0&perPage=1`).

| Fejl i formularen | Betydning |
|---|---|
| Ugyldige oplysninger | Monta afviste Client ID/secret. |
| Mangler adgang (scope) | Applikationen mangler scopet `charge-transactions`. |
| For mange forespørgsler | Monta svarede 429, eller kontoen holder stadig en pause efter et 429-svar (så sendes intet). Vent et minut, og prøv igen. |
| Kan ikke forbinde | Netværksfejl eller fejl hos Monta (5xx). |

Kontoen identificeres ved en nøgle, der er afledt af Monta-bruger-id'et (en SHA-256-værdi). Nøglen
er et pseudonym, ikke en hemmelighed: et numerisk bruger-id kan i princippet findes ud fra den
ved at afprøve mulige værdier. Samme Monta-konto kan ikke tilføjes to gange.

### 2. Abonnementsvilkår

| Felt | Startværdi | Bemærkning |
|---|---|---|
| Abonnementets navn | Oplad Ude 15 | Kun til visning. |
| Inkluderede kWh pr. kalendermåned | 250 | Decimalkomma eller -punktum. |
| Abonnementspris pr. måned (kr.) | 499 | Startværdi; kan ændres fra en given måned. |
| Gælder fra måned | indeværende måned | Hele kalendermåneder (`ÅÅÅÅ-MM`, årene 2000–2099, uden mellemrum). |
| Al offentlig opladning på kontoen er omfattet | fra | Uden bekræftelsen beregnes ingen pakke- eller merudgift (status *Ubestemt*). |

Findes der allerede et arkiv for samme Monta-konto (fx efter at integrationen blev fjernet og
tilføjet igen), springes dette trin over, og arkivet med dets vilkår og historik genbruges.

Efter opsætningen henter integrationen historikken i baggrunden. Sensoren *Historikimport*
viser fremdriften.

### Fornyede eller nye API-oplysninger

- **Genautentificering:** Afviser Monta oplysningerne, starter Home Assistant et
  genautentificeringsforløb. Indtast den fornyede secret.
- **Omkonfigurér:** Under integrationens menu kan Client ID og secret udskiftes.

I begge tilfælde skal oplysningerne tilhøre **samme Monta-konto**; en anden konto afvises.
Historik, enheds-id'er og indstillinger bevares. Vil du skifte konto, så tilføj integrationen
igen med den nye konto. Den får sit eget arkiv, og den gamle historik bevares adskilt.

## Indstillinger

**Indstillinger → Enheder og tjenester → Norlys Opladning → Konfigurér** har fire punkter.
Ændringer træder i kraft uden genindlæsning, og alle ændringer af vilkår, energitillæg,
gebyrer og dækning logges i arkivet. Måneder angives som `ÅÅÅÅ-MM` i årene 2000–2099.
Ændres opdateringsintervallet, synkroniseres der straks én gang, så næste hentning følger det
nye interval.

1. **Abonnementsvilkår fra en måned:** Nye vilkår gælder fra en hel kalendermåned. Tidligere
   perioder bevares, så afsluttede måneder ikke omskrives i det stille. Vilkår for en måned,
   der allerede er begyndt eller afsluttet, kræver en ekstra bekræftelse. Der beregnes **ingen
   pro rata** ved opstart eller pakkeskift midt i en måned.
2. **Energitillæg for en måned:** Sats i kr./kWh for **én** måned med status *Offentliggjort*
   eller *Budgetskøn* og en valgfri kilde. Satsen bruges **aldrig** automatisk i en ny måned.
   Uden sats er energitillæg, merudgift og i alt *ukendt*, ikke 0. Undtagelse: i en måned
   uden brugte pakke-kWh er energitillægget 0 uanset satsen.
3. **Gebyrer og faktura for en måned:** Gebyrer medregnes kun, når de er angivet særskilt. Det
   fakturerede beløb er kun til sammenligning og regnes først som bekræftet, når du har sat
   flueben.
4. **Synkronisering:**

| Indstilling | Standard | Interval |
|---|---|---|
| Opdateringsinterval | 15 min | 15–180 min |
| Forespørgsler pr. minut (eget budget) | 3 | 1–6 (Monta dokumenterer 10/min) |
| Data regnes som forældede efter | 3 timer | 1–72 timer |
| Fuld kontrol af arkivet | hver 30. dag | 7–365 dage |

## Enheder

Alle beløb er i DKK og gælder **indeværende kalendermåned** i Home Assistants tidszone, medmindre
andet er nævnt. Ukendte værdier vises som *ukendt*, aldrig som 0.

| Enhed | Forklaring |
|---|---|
| Opladet denne måned | kWh fra ladninger, der er stoppet i måneden. Attributter: antal ladninger, heraf med 0 kWh, ukendt energi og ikke-afsluttede. |
| Brugte pakke-kWh / Resterende pakke-kWh | Pakkeforbrug efter vilkårene for måneden. |
| Overforbrug | kWh ud over pakken. |
| Registreret pris denne måned | Summen af feltet `price` fra Monta. Det er ikke nødvendigvis det, Norlys fakturerer. |
| Beregnet pris for overforbrug | Den andel af den registrerede pris, der falder på overforbruget. |
| Energitillæg / Energitillæg sats | Tillæg på brugte pakke-kWh samt månedens sats med status og kilde. |
| Abonnement | Månedsprisen fra de gældende vilkår. |
| Merudgift (skøn) | Overforbrug + energitillæg + ikke-omfattede ladninger + særskilt angivne gebyrer. |
| I alt denne måned (skøn) / I alt sidste måned (skøn) | Abonnement + merudgift. |
| Beregningsstatus | *Fuldstændig*, *Foreløbig*, *Ubestemt* eller *Ikke konfigureret*; attributten `issues` angiver årsagen. |
| Seneste ladning | Stoptidspunkt for den seneste ladning. |
| Seneste vellykkede synkronisering, Historikimport, Forældede data | Diagnostik. |
| Knappen Anmod om fuld kontrol | Starter en fuld kontrol af arkivet. Det gør tjenesten `norlys_public_charging.request_full_check` også. Begge kan kun bruges af administratorer og automatiseringer. Kører en fuld kontrol allerede, sættes der ingen ny i kø; knappen og tjenesten skriver kun en INFO-linje i loggen, mens panelet viser *kører allerede*. Trykker en bruger uden administratorrettigheder, afvises anmodningen, men Home Assistant har allerede opdateret knappens tidspunkt for seneste tryk (det sker, før integrationen kan afvise). |

## Historikpanel og CSV-eksport

Panelet **Norlys Opladning** i sidebaren er kun synligt for administratorer. Det henter data
over Home Assistants godkendte WebSocket-forbindelse; hvert svar indeholder højst 12 måneder
eller 50 ladninger.

- **Oversigt:** den aktuelle måned, synkroniseringsstatus og en månedstabel (12 pr. side).
  Advarsler viser måneder, som den fulde kontrol ikke kunne læse (med tidspunkt for næste
  forsøg), måneder, som importen sprang over, og antallet af ladninger, der ikke hører til nogen
  måned.
- **Måned:** månedsvælger, forrige/næste, beregningen for måneden og ladningerne (50 pr. side).
  Månedslisten begynder ved den ældste ladning (eller en tidligere måned med bemærkningen
  *ladning uden brugbart id*). Tidsstempler før 2. januar 2000 eller fra
  31. december 2099 (UTC) regnes som ukendte (se [Beregningsmodel og forbehold](#beregningsmodel-og-forbehold)).
  Hver ladning viser fordelingen (Pakke, Delt, Overforbrug, 0 kWh, Ubestemt).
- **Pakkedækning pr. ladning:** *Automatisk*, *Omfattet* eller *Ikke omfattet*. Brug *Ikke
  omfattet* til ladninger, som abonnementet ikke dækker, fx på andre operatørers ladere. De
  bruger så ingen pakke-kWh, og hele den registrerede pris tæller som merudgift. Ændringer
  logges med en valgfri note.

![Historikpanelet – en måned (testdata)](docs/images/panel-maaned.png)

*Billederne viser testdata fra testene, ikke en rigtig konto.*

**CSV-eksport** (en måned eller hele historikken, standard-CSV eller dansk Excel med semikolon,
decimalkomma og BOM):

- Panelet beder om en signeret adresse, som gælder i 60 sekunder og kun for den indloggede
  bruger. Endpointet `/api/norlys_public_charging/export/{entry_id}` kræver desuden login og
  administratorrettigheder.
- Filen dannes i hukommelsen og sendes med `Cache-Control: no-store`. Der skrives intet til
  `www/` eller andre steder på disken.
- Fritekst, der kunne tolkes som en regnearksformel, får en apostrof foran: når den starter
  med `=`, `+`, `-`, `@`, tabulator eller linjeskift (også efter indledende mellemrum), og når
  et af tegnene `=`, `+`, `-`, `@` følger efter `,`, `;`, tabulator eller linjeskift inde i
  feltet.
- Filen indeholder ingen ladestander- eller adresseoplysninger.
- *Hele historikken* omfatter de måneder, panelet viser. Ladninger, der ikke hører til nogen af
  dem (se advarslen om ladninger uden måned i oversigten), bliver i arkivet, men kommer ikke
  med i eksporten.

## Langtidsstatistik

Integrationen skriver to eksterne statistikker med timeværdier efter stoptidspunkt:

- `norlys_public_charging:energy_<nøgle>` – kWh
- `norlys_public_charging:recorded_price_<nøgle>` – registreret pris i DKK

`<nøgle>` er den hashede kontonøgle. Statistikkerne kan vises i et *Statistik-graf*-kort.
Ændres historikken (fx en senere priskorrektion), genberegnes statistikken. SQLite-arkivet
er stadig kilden. Integrationen skriver ikke direkte i Recorder-databasen, kun gennem Home
Assistants dokumenterede statistik-API.

## Synkronisering og API-forbrug

Kun dokumenterede endpoints bruges: `POST /auth/token`, `POST /auth/refresh`, `GET /auth/me`,
`GET /charges` og `GET /charges/{id}`. Der bruges ingen Partner API, app-endpoints, webhooks
eller ændringsmarkører.

- **Løbende:** Ved hver opdatering (standard hvert 15. minut, se *Opdateringsinterval*) hentes
  et vindue med forrige og indeværende måned efter `createdAt`, side for side (højst 100 pr.
  side). Vinduet overlapper bevidst.
- **Ved start af Home Assistant** venter integrationen højst 20 sekunder på Monta og viser
  ellers arkivets data. Synkroniseringen fortsætter så i baggrunden med det samme, fx når et
  nyt login har brugt minuttets forespørgselsbudget. Home Assistants opstart venter ikke på
  denne fortsættelse.
- **Første import:** Ældre måneder hentes én ad gangen i baggrunden. Importen genoptages efter
  en genstart, og hver måned gemmes i én samlet transaktion.
- **Kontroller:** Siderne kontrolleres mod `meta` (sideantal, antal poster og dubletter). Ved
  uoverensstemmelse hentes måneden igen senere. Lykkes det ikke efter fem forsøg, ventes der
  1, 2, 4 … højst 24 timer, før måneden prøves igen. Efter tre mislykkede job går importen videre
  til ældre måneder; måneden forbliver ubekræftet, ses i attributten `import_skipped_months`
  og prøves igen af hulreparationen (forrige måned af den løbende synkronisering). Når måneden
  er læst, forsvinder den fra listen.
- **Dubletter og rettelser:** Ladninger identificeres ved `id`; den nyeste `updatedAt` vinder,
  og tidligere versioner gemmes som revisioner.
- **Ladninger uden brugbart id:** Leverer Monta en ladning, hvis `id` ikke er et almindeligt
  heltal, kan den ikke gemmes. Den tælles stadig med i sidekontrollen, så månedens øvrige
  ladninger gemmes som normalt. Antallet gemmes pr. oprettelsesmåned sammen med det tidligste
  og seneste tidspunkt, ladningen kan afregnes efter (stoptid, ellers start- eller
  oprettelsestid). Månederne fra oprettelsesmåneden – eller en tidligere afregningsmåned, fx
  når en offline lader indberetter en ladning efter midnat – til den seneste mulige
  afregningsmåned får bemærkningen *ladning uden brugbart id* og er mindst *Foreløbig*.
  Den seneste måned er mindst måneden efter oprettelsen, og indeværende måned så længe
  ladningen hverken har en stoptid eller er afsluttet. I den gennemgang markeres ingen
  ladninger som manglende fra API'et, og en advarsel i loggen nævner måneden.
  Oprettelsesmåneder før forrige måned læses igen én gang i døgnet (én måned ad gangen,
  normalt én forespørgsel), så en ladning, Monta har rettet, gemmes, og bemærkningerne følger
  ladningens status; forrige og indeværende måned læses alligevel ved hver løbende
  synkronisering (standard hvert 15. minut). Kun en
  gennemgang, der dækker hele måneden (eller den løbende måned frem til nu), kan nulstille
  antallet; et afbrudt eller forsinket job gør det ikke. Historikimporten afslutter aldrig ud
  fra sådanne ladninger alene: mangler der kun dem i Montas total efter en måned med
  ladninger, spørger den Monta med én forespørgsel, om der findes ældre ladninger, og
  fortsætter som normalt, hvis der gør. Måneder med bemærkningen vises i historikken, også
  hvis de ligger før den ældste gemte ladning.
- **Ikke-afsluttede ladninger:** Ladninger ældre end vinduet kontrolleres enkeltvis med
  `GET /charges/{id}` i begrænsede baggrundsjob. Fejler en kontrol, ventes der 30 min, 1 t,
  2 t … højst 24 t, og kontrolplanen for ladningen rykkes ikke frem. Et 403-svar for en enkelt
  ladning behandles som en API-fejl og starter ikke genautentificering.
- **Fuld kontrol:** Hver 30. dag (eller når du beder om det) gennemgås hele historikken igen,
  én måned ad gangen. Kan en måned ikke læses konsistent, registreres kontrollen **ikke** som
  gennemført: måneden vises i `full_check_failed_months`, og kontrollen gentages efter 1, 2, 4 …
  dage, dog højst det indstillede interval. Tidspunktet står i attributten `full_check_retry_at`.
  Afsluttede job slettes efter 30 dage, undtagen job fra en fuld kontrol, der stadig kører.
- **Forsvinder en ladning fra API'et,** slettes den ikke. Den markeres som "ikke længere i API",
  og måneden vises som begrænset.
- **Forespørgselsbudget:** Integrationen sender højst det indstillede antal forespørgsler pr.
  minut (standard 3, højst 6; Montas dokumenterede grænse er 10). Ved 429 respekteres `Retry-After`, uden aktiv ventesløjfe.
  Budgettet og en pause gælder pr. Monta-konto og bevares ved genindlæsning; under en pause
  viser opdateringen arkivets data uden at sende noget, og genautentificering venter også
  (formularen viser *For mange forespørgsler* uden at sende noget). Skal integrationen logge
  ind under en pause (ingen gemte tokens), prøver Home Assistant opsætningen igen senere.
- **Netværksfejl:** Ingen genautentificering, intet nulstilles, og historikken bevares.
  *Forældede data* slår til efter 3 timer uden vellykket synkronisering.
- **Afvist login:** Start af genautentificeringsforløb (se ovenfor). Baggrundsjobbene holder
  pause og prøver igen efter 30 minutter, så en midlertidig afvisning ikke stopper dem for
  altid. Tokens fra tidligere oplysninger genbruges aldrig efter ny Client ID eller secret.
- **Uventede fejl** i baggrundsjobbene (fx en diskfejl) logges som fejl med detaljer, og der
  ventes 1, 2, 4 … højst 60 minutter, før der prøves igen; baggrundsjobbene stopper ikke.
- **Tokens:** Access- og refresh-token gemmes i Home Assistants private lager (`.storage`).
  Refresh-tokens roteres og gemmes straks, og der kører aldrig to fornyelser samtidig.

## Beregningsmodel og forbehold

Modellen for en måned:

1. Ladninger grupperes efter **stoptidspunkt** i Home Assistants tidszone (sommertid håndteres).
2. Energi er `consumedKwh`. Feltet `cost` bruges ikke.
3. Pakkens kWh bruges **kronologisk**. Den ladning, der krydser grænsen, deles forholdsmæssigt.
4. **Pris for overforbrug** = den registrerede pris (`price`) for de kWh, der ligger ud over
   pakken.
5. **Energitillæg** = brugte pakke-kWh × månedens sats.
6. **Merudgift** = pris for overforbrug + energitillæg (+ ikke-omfattede ladninger +
   særskilt angivne gebyrer).
7. **I alt** = abonnement + merudgift. Alle beløb regnes med `Decimal` og afrundes til øre pr.
   komponent.

**Eksempel** (testdata for november 2026, Oplad Ude 15, energitillæg 1,35 kr./kWh
offentliggjort): 29 ladninger, heraf 23 med energi og 6 med 0 kWh, i alt 482,72 kWh og
1.692,30 kr. registreret. Pakke 250 kWh → overforbrug 232,72 kWh → pris for overforbrug
814,37 kr.; energitillæg 250 × 1,35 = 337,50 kr.; merudgift 1.151,87 kr.; i alt 499 +
1.151,87 = **1.650,87 kr.**

**Forbehold:**

- Det er et **skøn**, ikke en faktura. Norlys' faktura er afgørende. Indtast den gerne under
  *Gebyrer og faktura* for at sammenligne.
- Linjen "Operatørtransaktion – Afregning på Wallet-saldo" i Monta er **ikke** en
  tilbagebetaling og indgår ikke i beregningen.
- Pakken gælder efter Norlys' vilkår; integrationen kan ikke selv se, om en ladning er omfattet.
  Marker undtagelser som *Ikke omfattet* i panelet.
- Andre Monta-konti beregnes kun, når du udtrykkeligt bekræfter, at opladningen er omfattet.
  Ladninger markeret *Ikke omfattet* (antal, kWh og pris) vises også, når der ikke er vilkår,
  eller dækningen ikke er bekræftet.
- Der er **ingen pro rata-regel**, hverken ved opstart eller pakkeskift midt i en måned.
- **Manglende oplysninger bliver aldrig til 0.** Ukendt energi gør de efterfølgende fordelinger
  ubestemte, og en ufuldstændig synkronisering gør måneden *Foreløbig* eller *Ubestemt*.
  Datakvalitetsproblemer (ukendt energi, manglende eller negativ pris, anden valuta, manglende
  stoptid) gør altid måneden mindst *Foreløbig*; en negativ pris bruges aldrig som et beløb.
  En ladning uden kendt status regnes som ikke afsluttet. En pris på præcis 0 kræver ingen
  valuta. Tidsstempler før 2. januar 2000 eller fra 31. december 2099 (UTC), fx `1970-01-01`
  eller `9999-12-31`, regnes som ukendte; grænserne sikrer, at ethvert kendt tidspunkt i
  enhver tidszone hører til en måned mellem 2000-01 og 2099-12. En afsluttet ladning med ukendt stoptid henføres efter starttid (eller
  oprettelsestid) og gør måneden mindst *Foreløbig* (manglende stoptid). Ladninger, der ikke
  kan henføres til nogen måned, der kan vises – uden noget brugbart tidspunkt eller med en
  stoptid efter indeværende måned – tælles i oversigtens advarsel og i attributten
  `sessions_without_month`; de indgår ikke i nogen beregning, før de kan placeres.
  Ladninger med 0 kWh bevares; positiv energi tæller med, også hvis ladningen stoppede med en
  fejl.

## Opdatering

1. Tag en backup: **Indstillinger → System → Sikkerhedskopier**.
2. HACS viser en opdatering under **Norlys Opladning**. Klik **Opdater/Download**.
3. Genstart Home Assistant.

Ændres arkivets skema i en ny version, migreres det automatisk ved start, og der gemmes først
en kopi (`archive_<nøgle>.sqlite3.schema<N>.bak`). Et arkiv fra en **nyere** version åbnes
ikke af en ældre version; integrationen fejler i så fald synligt i stedet for at ændre filen.

## Arkiv: placering, backup, gendannelse og fjernelse

- **Placering:** `<config>/norlys_public_charging/archive_<nøgle>.sqlite3`. Der er én fil pr.
  Monta-konto, og `<nøgle>` er den afledte kontonøgle (se ovenfor). Filen ligger uden for
  `custom_components` og `www`.
- **Backup:** Arkivet ligger i konfigurationsmappen og kommer derfor med i Home Assistants
  almindelige backups. Mens en backup tages, holder integrationen skrivninger tilbage, så
  filen er konsistent. En integration, der startes under en backup, venter, til den er færdig;
  det gælder også, når backuppen begynder midt i opstarten. Meldes afslutningen ikke, genoptages
  skrivninger og opstart efter 30 minutter, medmindre Home Assistants backup-manager stadig
  melder, at en backup oprettes. Så spørges der hvert minut, en advarsel i loggen fortæller, at
  skrivninger venter, og efter højst 6 timer genoptages de under alle omstændigheder (med en
  advarsel), fx hvis et Supervisor-job, som Home Assistant har startet, aldrig afsluttes.
  Backups, der startes direkte i Supervisor (fx fra kommandolinjen eller et backup-tilføjelses-
  program), meldes ikke af backup-manageren; for dem gælder grænsen på 30 minutter. Unload
  venter ikke på backuppen; en tilbageholdt skrivning annulleres helt, aldrig halvt.
- **Låst arkiv:** Er arkivfilen låst, disken fuld, eller sker der en I/O-fejl ved åbning, prøver
  Home Assistant opsætningen igen automatisk. En ulæselig fil giver en synlig fejl.
- **Gendannelse:** Gendan en Home Assistant-backup som normalt. Alternativt: stop Home
  Assistant, kopiér arkivfilen tilbage til `<config>/norlys_public_charging/`, og start igen.
  Filen skal høre til samme Monta-konto; en fil fra en anden konto afvises.
- **Fjernelse:** Når integrationen slettes i brugerfladen, slettes de gemte tokens, mens
  **arkivet og statistikken bevares**, så historikken ikke går tabt ved en fejl. Vil du fjerne
  alt:
  1. Slet integrationen under **Enheder og tjenester**.
  2. Slet `<config>/norlys_public_charging/` (fx med File editor eller Samba).
  3. Slet statistikkerne under **Udviklerværktøjer → Statistik**.
  4. Afinstallér i HACS, og genstart.

## Migrering fra en gammel YAML-opsætning

Har du tidligere hentet Monta-data med YAML (fx `rest`, `command_line`, scripts, pyscript eller
AppDaemon), så undgå at to opsætninger poller samtidig. De deler forespørgselsgrænsen, og
Montas refresh-tokens kan kun bruges én gang, så to klienter med samme applikation kan
logge hinanden ud.

1. Tag en backup.
2. Fjern eller udkommentér de gamle YAML-sensorer, kommandoer og automatiseringer, der kalder
   Monta, og genstart.
3. Kontrollér i loggen, at der ikke længere kommer kald fra den gamle opsætning.
4. Installér og opsæt integrationen som beskrevet ovenfor. Indtast Client ID og secret i
   brugerfladen. Integrationen læser ingen YAML, og en `norlys_public_charging:`-blok i
   `configuration.yaml` giver en fejl i loggen.
5. Fjern de gamle hemmeligheder fra `secrets.yaml`, når de ikke længere bruges.
6. De gamle sensorers historik bliver i Recorder under deres gamle entity-id'er. Den nye
   integration henter sin egen historik fra API'et. Giv ikke de nye enheder de gamle id'er,
   hvis betydning eller enhed er forskellig.

## Diagnostik og fejlsøgning

**Download diagnostik** under integrationen. Filen indeholder **ingen** Client ID, secret,
tokens, konto-id, kontonøgle, ladnings-id'er eller ladesteder. Den indeholder versioner,
indstillinger, status for tokens (ja/nej), forespørgselsbudget, synkroniseringsstatus,
importfremdrift, antal poster i arkivet og månedssummer.

Fejlsøgningslog:

```yaml
logger:
  logs:
    custom_components.norlys_public_charging: debug
```

| Symptom | Mulig årsag |
|---|---|
| *Forældede data* er tændt | Netværksfejl eller 429 i mere end 3 timer. Se attributterne `last_error` og `rate_limited_until`. |
| Beregningsstatus *Ubestemt* | Energitillæg for måneden mangler, dækning er ikke bekræftet, eller en ladning mangler energi. Se `issues`. |
| Genautentificering kræves | Client secret er fornyet eller applikationen slettet hos Monta. |
| *Historikimport* står længe på *I gang* | Det er normalt ved lang historik; importen kører højst det indstillede antal forespørgsler pr. minut (standard 3). |
| Integrationen står på *Prøver igen* | En backup er i gang, arkivfilen er låst, disken er fuld, eller Monta har bedt om en pause (429). Home Assistant prøver selv igen. |

## Privatliv og sikkerhed

- Client ID og secret gemmes kun i Home Assistants konfiguration; tokens i `.storage`.
- Arkivet indeholder dine ladninger, som Monta leverer dem, inklusive felter om ladestander.
  Det ligger kun lokalt og i dine backups. Behandl backups som private.
- Panel, CSV, sensorattributter og diagnostik viser ingen ladestander- eller adresseoplysninger.
- Panelet, WebSocket-kommandoerne, tjenesten, knappen til fuld kontrol og CSV-eksporten er kun
  for administratorer (knap og tjeneste også for automatiseringer).
- CSV-felter med fritekst neutraliseres mod regnearksformler, også efter `,`, `;`, tabulator og
  linjeskift, så filen er sikker uanset hvilket skilletegn regnearket bruger.
- Kontonøglen i enheds-, entitets- og statistik-id'er er et pseudonym, ikke en hemmelighed
  (se *Opsætning*). Tokens vises aldrig i logs.

## Udvikling og tests

```bash
python3.14 -m venv .venv && . .venv/bin/activate
pip install -r requirements_test.txt
pytest
```

Testene kører uden netværk mod en falsk Monta-server, der implementerer de dokumenterede
endpoints. De dækker blandt andet:

- novemberdata (482,72 kWh / 1.650,87 kr.)
- login, genautentificering og tokenrotation
- sidedeling, genstart midt i import, 429 og netværksfejl
- manglende data, dubletter, priskorrektioner og gamle åbne ladninger
- adskilte konti, månedsskift og sommertid, manglende energitillæg
- mange års historik med begrænset antal forespørgsler
- at arkiv-I/O aldrig kører i event-loopet, og at unload ikke efterlader job
- backup under opstart og drift (også en backup, der aldrig slutter), låst arkiv, pause efter
  429 på tværs af genindlæsning, at Home Assistants opstart ikke venter på synkroniseringen
- usandsynlige tidsstempler, ladninger uden måned og ladninger uden brugbart id (løbende
  synkronisering, import der ikke stopper for tidligt, afregning før oprettelsesmåneden,
  daglig genlæsning og delvise gennemgange), migrering af arkivskemaet (også
  udviklingsudgaver) og en ny backup midt i en udløbende pause
- administratorkrav for tjeneste og knap, CSV-formelneutralisering og månedsgrænser

GitHub Actions kører HACS-validering, hassfest og pytest
(`.github/workflows/validate.yml`, `.github/workflows/tests.yml`).

Fixturen `tests/fixtures/norlys_november_2026.json` er **testdata**. Den må ikke importeres som
rigtige kontoposter.

## Licens

MIT – se [LICENSE](LICENSE). Norlys og Monta er varemærker tilhørende deres respektive ejere.
Projektet er ikke tilknyttet nogen af dem.
